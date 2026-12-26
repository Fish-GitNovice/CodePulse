"""SubAgent 子 Agent 与任务分发。

覆盖五层：角色定义（解析 / 目录 / 内置）、工具过滤多层防线、Agent 的
run_to_completion、统一 Agent 工具的两条路径与嵌套阻断、后台任务管理与通知。
"""
import asyncio
import json
from pathlib import Path

import pytest

from codepulse.agent import MAX_ITERATIONS_NOTICE, Agent, MaxTurnsReached, PlanMode, ToolPhase
from codepulse.agent.agent_tool import AgentTool, SubAgentHost
from codepulse.agent.context import active_agent
from codepulse.agent.fork import FORK_BOILERPLATE_TAG, build_forked_messages, is_fork_context
from codepulse.agent.launch import ForkLaunchOpts, launch_fork
from codepulse.config import ConfigError, ProviderConfig, load as load_config
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.permission import PermissionEngine
from codepulse.subagent import (
    Catalog,
    Source,
    builtin_definitions,
    load_catalog,
    parse_definition,
)
from codepulse.task import Manager, Status, TaskBusy, TaskNotFound, task_detail, task_row
from codepulse.task.tools import SendMessageTool, TaskGetTool, TaskListTool, TaskStopTool
from codepulse.tool import new_default_registry
from codepulse.tool.filter import (
    AGENT_META_TOOLS,
    ALL_AGENT_DISALLOWED_TOOLS,
    ASYNC_AGENT_ALLOWED_TOOLS,
    FilterParams,
    apply_agent_tool_filter,
    background_denied_tools,
    is_mcp_or_skill,
)

ALL_TOOLS = [
    "read", "write", "edit", "run", "find", "search",
    "Agent", "TaskList", "TaskGet", "TaskStop", "SendMessage",
    "load_skill", "install_skill", "mcp__docs__search",
]


# ── 脚手架 ────────────────────────────────────────────────────


class FakeProvider:
    """按 `stream(request)` 形态实现，脚本按请求序号取用。"""

    name = model = "fake"
    context_window = 100_000

    def __init__(self, script: list[list]) -> None:
        self.script = script
        self.requests = []

    async def stream(self, request):
        index = min(len(self.requests), len(self.script) - 1)
        self.requests.append(request)
        for event in self.script[index]:
            if isinstance(event, Exception):
                raise event
            yield event


class HeldProvider(FakeProvider):
    """第一轮流永不结束，用来构造「跑很久」的子 Agent。"""

    def __init__(self, script: list[list]) -> None:
        super().__init__(script)
        self.release = asyncio.Event()

    async def stream(self, request):
        index = min(len(self.requests), len(self.script) - 1)
        self.requests.append(request)
        if index == 0:
            await self.release.wait()
        for event in self.script[index]:
            yield event


def make_host(provider, root: Path, *, prompt=None, engine=None) -> SubAgentHost:
    registry = new_default_registry(root)
    return SubAgentHost(
        provider=provider,
        registry=registry,
        permission_engine=engine or PermissionEngine(root, user_dir=root / "no-user"),
        permission_prompt=prompt,
        version="test",
        cwd=str(root),
        system_prompt="父 Agent 的系统提示",
    )


def write_agent(root: Path, name: str, body: str, **fields) -> Path:
    directory = root / ".codepulse" / "agents"
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {name}"]
    for key, value in fields.items():
        lines.append(f"{key}: {json.dumps(value) if isinstance(value, (list, dict)) else value}")
    lines += ["---", "", body]
    path = directory / f"{name}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def confirmed_catalog(root: Path, *, user_dir: Path, name: str):
    """加载项目角色并确认其中一个：项目级定义默认要过信任门（subagent/trust.py）。"""
    from codepulse.subagent import load_catalog_with_pending
    from codepulse.subagent.catalog import confirm_pending

    trust = Path(user_dir).parent / "agent_trust.yaml"
    catalog, pending = load_catalog_with_pending(root, user_dir=user_dir, trust_path=trust)
    assert name in [item.name for item in pending], [item.name for item in pending]
    assert confirm_pending(catalog, name) is not None
    return catalog


def run_agent(root: Path, script: list[list], **kwargs):
    conv = Conversation()
    conv.add_user("任务")
    provider = FakeProvider(script)
    agent = Agent(provider, new_default_registry(root), "system", cwd=str(root), **kwargs)

    async def collect():
        return [event async for event in agent.run(conv, mode=PlanMode.NORMAL)]

    events = asyncio.run(collect())
    return conv, provider, events


# ── 角色定义解析 ──────────────────────────────────────────────


def test_parse_definition_full_and_minimal():
    full = parse_definition(
        """---
name: security-reviewer
description: 代码安全审查专家
tools: [read, search]
disallowedTools: [write, run]
model: opus
maxTurns: 20
permissionMode: acceptEdits
background: true
---

你是安全审查 Agent。
""",
        "/tmp/security-reviewer.md",
        Source.PROJECT,
    )
    assert (full.name, full.description) == ("security-reviewer", "代码安全审查专家")
    assert full.tools == ["read", "search"]
    assert full.disallowed_tools == ["write", "run"]
    assert full.model == "opus" and full.max_turns == 20
    assert full.permission_mode == "acceptEdits" and full.dont_ask is False
    assert full.background is True
    assert full.system_prompt == "你是安全审查 Agent。"
    assert full.source is Source.PROJECT and full.file_path.endswith(".md")

    minimal = parse_definition("---\nname: x\ndescription: y\n---\nbody", "x.md", Source.USER)
    assert minimal.model == "inherit" and minimal.max_turns == 0
    assert minimal.permission_mode == "default" and minimal.background is False


def test_parse_definition_fallbacks_and_errors(capsys):
    # dontAsk 是子 Agent 专属模式：解析成 dont_ask 开关 + default 权限模式。
    dont_ask = parse_definition("---\nname: a\ndescription: d\npermissionMode: dontAsk\n---\nb", "a.md", Source.USER)
    assert dont_ask.dont_ask is True and dont_ask.permission_mode == "default"

    # 非法字段降级而不是报错。
    degraded = parse_definition("---\nname: b\ndescription: d\nmodel: gpt-4\npermissionMode: weird\nmaxTurns: 很多\n---\nb", "b.md", Source.USER)
    assert degraded.model == "inherit" and degraded.permission_mode == "default" and degraded.max_turns == 0
    err = capsys.readouterr().err
    assert 'unknown model "gpt-4"' in err and 'unknown permissionMode "weird"' in err

    with pytest.raises(ValueError, match="缺少 description"):
        parse_definition("---\nname: c\n---\nb", "c.md", Source.USER)
    with pytest.raises(ValueError, match="非法的 Agent 名称"):
        parse_definition("---\nname: 1bad\ndescription: d\n---\nb", "c.md", Source.USER)
    with pytest.raises(ValueError, match="闭合"):
        parse_definition("---\nname: c\ndescription: d\n", "c.md", Source.USER)
    with pytest.raises(ValueError, match="起始"):
        parse_definition("name: c\n", "c.md", Source.USER)


# ── 角色目录 ──────────────────────────────────────────────────


def test_builtin_definitions_are_shipped_with_the_package():
    definitions = {item.name: item for item in builtin_definitions()}
    assert set(definitions) == {"Explore", "Plan", "general-purpose"}
    # 内置 Explore 用 inherit 而不是写死 haiku：本仓库的 model 是用户配置的模型名
    # （可能是 gpt-5.5 之类），写死一个 Anthropic 档位会让别的端点直接报错。
    assert definitions["Explore"].model == "inherit"
    assert definitions["Explore"].disallowed_tools == ["write", "edit", "Agent"]
    assert definitions["Explore"].permission_mode == "plan"
    assert definitions["Plan"].permission_mode == "plan" and definitions["Plan"].max_turns == 15
    assert definitions["general-purpose"].disallowed_tools == []
    assert definitions["Explore"].source is Source.BUILTIN


def test_catalog_precedence_and_resolution(tmp_path, capsys):
    user = tmp_path / "user"
    project = tmp_path / "work"
    trust = tmp_path / "agent_trust.yaml"
    (user / ".codepulse" / "agents").mkdir(parents=True)
    (user / ".codepulse" / "agents" / "Explore.md").write_text("---\nname: Explore\ndescription: 用户级\n---\n用户版", encoding="utf-8")
    write_agent(project, "reviewer", "项目级自定义角色", description="审查")
    (project / ".codepulse" / "agents" / "broken.md").write_text("没有 frontmatter", encoding="utf-8")

    catalog = load_catalog(project, user_dir=user, trust_path=trust)
    assert catalog.resolve("Explore").description == "用户级"
    assert catalog.resolve("Explore").source is Source.USER
    assert catalog.resolve("explore").name == "Explore"          # 大小写不敏感
    # 项目级定义要先确认（见 subagent/trust.py），未确认时只在待确认清单里。
    assert catalog.resolve("reviewer") is None
    assert [item.name for item in catalog.pending] == ["reviewer"]
    assert "broken.md" in capsys.readouterr().err                # 坏文件被跳过
    assert catalog.names() == ["Explore", "general-purpose", "Plan"]

    from codepulse.subagent.catalog import confirm_pending

    confirm_pending(catalog, "reviewer")
    assert catalog.resolve("reviewer").source is Source.PROJECT
    assert catalog.resolve("nope") is None
    assert catalog.names() == ["Explore", "general-purpose", "Plan", "reviewer"]

    # 非内置名：项目级正常覆盖用户级
    write_agent(user, "custom", "用户版", description="用户级")
    write_agent(project, "custom", "项目版", description="项目级")
    catalog = load_catalog(project, user_dir=user, trust_path=trust)
    assert [item.name for item in catalog.pending] == ["custom"]
    assert catalog.resolve("custom").source is Source.USER       # 确认前仍是用户版
    confirm_pending(catalog, "custom")
    assert catalog.resolve("custom").source is Source.PROJECT
    assert catalog.resolve("custom").description == "项目级"

    # 内置名：项目级即使"确认"也不允许替换（连待确认清单都不进）
    write_agent(project, "Explore", "项目版", description="项目级")
    catalog = load_catalog(project, user_dir=user, trust_path=trust)
    assert catalog.resolve("Explore").source is Source.USER
    assert catalog.pending == []
    assert sorted(item.name for item in catalog.list_by_source(Source.PROJECT)) == ["custom", "reviewer"]
    assert catalog.fork_definition().is_fork() is True


def test_empty_catalog_is_valid(tmp_path):
    catalog = load_catalog(tmp_path, user_dir=tmp_path / "nouser")
    assert catalog.names() == ["Explore", "general-purpose", "Plan"]
    assert Catalog().names() == []


# ── 工具过滤多层防线 ──────────────────────────────────────────


def test_filter_constants():
    assert ALL_AGENT_DISALLOWED_TOOLS == ["Agent"]
    assert "run" in ASYNC_AGENT_ALLOWED_TOOLS and "Agent" not in ASYNC_AGENT_ALLOWED_TOOLS
    assert AGENT_META_TOOLS == ["TaskList", "TaskGet", "TaskStop", "SendMessage"]
    assert is_mcp_or_skill("mcp__x__y") and not is_mcp_or_skill("run")


def test_apply_agent_tool_filter_layers():
    plain = apply_agent_tool_filter(FilterParams(all=ALL_TOOLS))
    assert "Agent" not in plain and "TaskList" in plain and "read" in plain

    background = apply_agent_tool_filter(FilterParams(all=ALL_TOOLS, background=True))
    assert set(background) == {"read", "write", "edit", "run", "find", "search", "load_skill", "mcp__docs__search"}
    assert "install_skill" not in ASYNC_AGENT_ALLOWED_TOOLS

    forked = apply_agent_tool_filter(FilterParams(all=ALL_TOOLS, background=True, fork=True))
    assert "Agent" in forked  # Fork 保留 Agent 工具，靠调用入口拦截

    assert "run" not in apply_agent_tool_filter(FilterParams(all=ALL_TOOLS, disallowed=["run"]))
    assert apply_agent_tool_filter(FilterParams(all=ALL_TOOLS, allowed=["read", "search"])) == ["read", "search"]
    both = apply_agent_tool_filter(FilterParams(all=ALL_TOOLS, allowed=["read", "run"], disallowed=["run"]))
    assert both == ["read"]

    # 后台 + 白名单：先取后台白名单交集，再按角色白名单收窄
    assert apply_agent_tool_filter(FilterParams(all=ALL_TOOLS, background=True, allowed=["run", "search", "Agent"])) == ["run", "search"]
    # 后台元工具：is_system 会绕过白名单，必须显式剔除
    assert background_denied_tools(True) == AGENT_META_TOOLS
    assert background_denied_tools(False) == []


# ── Fork 消息构造 ─────────────────────────────────────────────


def test_build_forked_messages_copies_history_and_fixes_dangling_tool_use():
    assert len(build_forked_messages([], "任务")) == 1
    only = build_forked_messages([], "任务")[0]
    assert only.role == "user" and only.content.startswith(FORK_BOILERPLATE_TAG) and only.content.endswith("任务")

    parent = Conversation()
    parent.add_user("原始需求")
    parent.add_assistant("我来看看", tool_uses=[ToolUseBlock("a", "read", {"path": "x"})])
    parent.add_tool_results([ToolResultBlock("a", "内容", False)])
    parent.add_assistant("看完了", tool_uses=[ToolUseBlock("b", "read", {"path": "y"}), ToolUseBlock("c", "search", {"pattern": "z"})])
    forked = build_forked_messages(parent.messages(), "继续")

    assert len(forked) == 6  # 4 条父消息 + 补齐的 placeholder + 任务
    assert [m.role for m in forked] == ["user", "assistant", "user", "assistant", "user", "user"]
    placeholder = forked[4].tool_results
    assert [item.tool_use_id for item in placeholder] == ["b", "c"]
    assert all(item.is_error for item in placeholder)
    assert forked[-1].content.endswith("继续")
    # 深拷贝：改 forked 不影响父对话
    forked[0].content = "改了"
    assert parent.history[0].content == "原始需求"


def test_is_fork_context_detects_boilerplate():
    forked = build_forked_messages([], "任务")
    assert is_fork_context(forked) is True
    assert is_fork_context(Conversation().messages()) is False


# ── run_to_completion ────────────────────────────────────────


def test_run_to_completion_returns_last_assistant_text(tmp_path):
    provider = FakeProvider([[TextDelta("先"), TextDelta("看"), StreamEnd(input_tokens=3, output_tokens=4)]])
    agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), origin="definition")
    conv = Conversation()
    assert asyncio.run(agent.run_to_completion(conv, "做个事")) == "先看"
    assert [m.role for m in conv.history] == ["user", "assistant"]
    assert conv.history[0].content == "做个事"


def test_run_to_completion_executes_tools_and_reports_events(tmp_path):
    provider = FakeProvider([
        [ToolCallComplete("a", "write", {"path": "a.txt", "content": "hello"}), StreamEnd(stop_reason="tool_calls", input_tokens=10)],
        [ToolCallComplete("proof", "verify_task", {"checks": [
            {"kind": "file_contains", "path": "a.txt", "contains": "hello"}]}),
         StreamEnd(stop_reason="tool_calls", input_tokens=3)],
        [TextDelta("写好了"), StreamEnd(input_tokens=5, output_tokens=2)],
    ])

    async def approve(request):
        return "allow_once"

    agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), permission_prompt=approve, origin="definition")
    events: asyncio.Queue = asyncio.Queue()

    async def run():
        return await agent.run_to_completion(Conversation(), "写文件", events)

    assert asyncio.run(run()) == "写好了"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "hello"
    forwarded = []
    while not events.empty():
        forwarded.append(events.get_nowait())
    assert [(e.tool.name, e.tool.phase) for e in forwarded if e.tool] == [
        ("write", ToolPhase.START),
        ("write", ToolPhase.END),
        ("verify_task", ToolPhase.START),
        ("verify_task", ToolPhase.END),
    ]
    assert sum(e.input_tokens for e in forwarded) == 10 + 3 + 5
    assert agent.completion_report["status"] == "completed"


def test_run_to_completion_raises_on_max_turns(tmp_path):
    script = [[ToolCallComplete("a", "find", {"pattern": "*"}), StreamEnd(stop_reason="tool_calls")]]
    provider = FakeProvider(script)
    agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), max_turns=2, origin="definition")

    async def run():
        return await agent.run_to_completion(Conversation(), "一直调工具")

    with pytest.raises(MaxTurnsReached) as excinfo:
        asyncio.run(run())
    assert MAX_ITERATIONS_NOTICE not in excinfo.value.final_text


def test_run_to_completion_maps_cancellation_and_errors(tmp_path):
    async def cancel_after_start():
        provider = HeldProvider([[TextDelta("x"), StreamEnd()]])
        agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), origin="definition")
        task = asyncio.create_task(agent.run_to_completion(Conversation(), "任务"))
        await asyncio.sleep(0.05)          # 让子 Agent 真的跑起来并停在 provider 上
        task.cancel()
        return await task

    # run 会把取消转成终态事件，run_to_completion 必须还原成 CancelledError，
    # 否则后台任务管理器会把它记成「正常完成」。
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancel_after_start())

    failing = Agent(FakeProvider([[RuntimeError("模型炸了")]]), new_default_registry(tmp_path), "system", cwd=str(tmp_path), origin="definition")
    with pytest.raises(RuntimeError, match="模型炸了"):
        asyncio.run(failing.run_to_completion(Conversation(), "任务"))


# ── 权限：dont_ask 与升级回调 ─────────────────────────────────


def test_dont_ask_denies_operations_without_consent(tmp_path):
    provider = FakeProvider([
        [ToolCallComplete("a", "run", {"command": "echo hi"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("done"), StreamEnd()],
    ])
    agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), dont_ask=True, origin="definition")
    conv = Conversation()
    with pytest.raises(RuntimeError, match="blocked") as caught:
        asyncio.run(agent.run_to_completion(conv, "跑命令"))
    assert str(caught.value).splitlines()[-1] == "done"
    assert agent.completion_report["status"] == "needs_attention"
    # 不询问不能等于自动批准；需要授权的命令没有执行。
    payload = json.loads(provider.requests[1].messages[-1].tool_results[0].content)
    assert payload["is_error"] and payload["code"] == "permission_denied"


def test_approval_upgrader_receives_labelled_request(tmp_path):
    seen = []

    async def upgrader(request):
        seen.append(request)
        return "allow_once", True

    script = [
        [ToolCallComplete("a", "run", {"command": "echo hi"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("done"), StreamEnd()],
    ]
    proof = [ToolCallComplete("proof", "verify_task", {"checks": [
        {"kind": "tool_result", "tool_id": "a", "contains": "hi"}]}), StreamEnd(stop_reason="tool_calls")]
    approved = FakeProvider([script[0], proof, script[1]])
    agent = Agent(approved, new_default_registry(tmp_path), "system", cwd=str(tmp_path), approval_upgrader=upgrader, origin="definition")
    assert asyncio.run(agent.run_to_completion(Conversation(), "跑命令")) == "done"
    assert agent.completion_report["status"] == "completed"
    assert seen and seen[0].tool_name == "run"

    # upgrader 说「没处理」时退回自己的审批通道；没有审批通道就是明确的拒绝理由
    async def decline(request):
        return "", False

    provider = FakeProvider(script)
    agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), approval_upgrader=decline, origin="definition")
    with pytest.raises(RuntimeError, match="blocked"):
        asyncio.run(agent.run_to_completion(Conversation(), "跑命令"))
    result = json.loads(provider.requests[1].messages[-1].tool_results[0].content)
    assert result["is_error"] is True and "无法询问" in result["content"]


# ── Agent 工具 ────────────────────────────────────────────────


def test_agent_tool_validates_arguments(tmp_path):
    provider = FakeProvider([[TextDelta("x"), StreamEnd()]])
    catalog = load_catalog(tmp_path, user_dir=tmp_path / "nouser")
    tool = AgentTool(catalog, Manager(), lambda: make_host(provider, tmp_path))

    assert tool.name == "Agent" and tool.read_only is False and tool.is_system is False
    assert tool.parameters["required"] == ["prompt", "description"]
    assert "Explore" in tool.description and "Plan" in tool.description

    for args, fragment in (
        ({"description": "d"}, "prompt 不能为空"),
        ({"prompt": "p"}, "description 不能为空"),
        ({"prompt": "p", "description": "d", "nope": 1}, "未知参数"),
        ("not json", "合法 JSON"),
    ):
        result = asyncio.run(tool.execute(args))
        assert result.is_error and fragment in result.content


def test_agent_tool_definition_path_returns_final_text(tmp_path):
    provider = FakeProvider([[TextDelta("探索完成：3 个文件"), StreamEnd()]])
    catalog = load_catalog(tmp_path, user_dir=tmp_path / "nouser")
    host = make_host(provider, tmp_path)
    tool = AgentTool(catalog, Manager(), lambda: host)

    result = asyncio.run(tool.execute({"prompt": "找 py 文件", "description": "探索", "subagent_type": "Explore"}))
    assert result.is_error is False and result.content == "探索完成：3 个文件"
    request = provider.requests[0]
    assert request.system.stable.startswith('【身份与能力】')
    assert '父 Agent 的系统提示' in request.system.stable
    assert '你是 CodePulse 的资料与文件调查专家' in request.system.stable
    names = [item["name"] for item in request.tools]
    assert "write" not in names and "edit" not in names and "Agent" not in names


def test_agent_tool_unknown_type_and_ready_guard(tmp_path):
    provider = FakeProvider([[TextDelta("x"), StreamEnd()]])
    catalog = load_catalog(tmp_path, user_dir=tmp_path / "nouser")
    tool = AgentTool(catalog, Manager(), lambda: make_host(provider, tmp_path))
    result = asyncio.run(tool.execute({"prompt": "p", "description": "d", "subagent_type": "nope"}))
    assert result.is_error and result.code == "unknown_subagent" and "nope" in result.content

    offline = AgentTool(catalog, Manager(), lambda: None)
    result = asyncio.run(offline.execute({"prompt": "p", "description": "d"}))
    assert result.is_error and result.code == "provider_unavailable"


def test_agent_tool_background_path_and_disabled_switch(tmp_path):
    provider = FakeProvider([[TextDelta("后台结果"), StreamEnd(input_tokens=2, output_tokens=3)]])
    catalog = load_catalog(tmp_path, user_dir=tmp_path / "nouser")
    manager = Manager()
    tool = AgentTool(catalog, manager, lambda: make_host(provider, tmp_path))

    async def run():
        result = await tool.execute({"prompt": "干活", "description": "后台", "subagent_type": "general-purpose", "run_in_background": True, "name": "worker"})
        await manager.wait_all()
        return result

    result = asyncio.run(run())
    payload = json.loads(result.content)
    assert payload["status"] == "async_launched" and payload["task_id"].startswith("task_")
    task = manager.by_name("worker")
    assert task.status is Status.COMPLETED and task.result == "后台结果"
    assert task.usage.input == 2 and task.usage.output == 3

    disabled = AgentTool(catalog, manager, lambda: make_host(provider, tmp_path), bg_enabled=False)
    assert asyncio.run(disabled.execute({"prompt": "p", "description": "d"})).code == "background_disabled"
    assert asyncio.run(disabled.execute({"prompt": "p", "description": "d", "run_in_background": True})).code == "background_disabled"


@pytest.mark.parametrize('loading', ['full', 'adaptive'])
def test_agent_tool_fork_path_inherits_conversation(tmp_path, loading):
    provider = FakeProvider([[TextDelta("fork 结果"), StreamEnd()]])
    catalog = load_catalog(tmp_path, user_dir=tmp_path / "nouser")
    manager = Manager()
    host = make_host(provider, tmp_path)
    tool = AgentTool(catalog, manager, lambda: host)
    host.registry.register(tool)          # Fork 保留 Agent 工具的前提是它已注册

    parent = Conversation()
    parent.add_user("之前聊的内容")

    async def run():
        with active_agent(Agent(provider, host.registry, "sys", tool_loading=loading), parent):
            result = await tool.execute({"prompt": "顺便做件事", "description": "fork"})
            # Fork 也是异步启动的后台任务：必须等它收尾再读 provider.requests。
            # 兄弟用例（后台路径）一直有这一步；这里原来没有，只是碰巧靠"子 Agent
            # 全程没有真正的挂起点"跑通——Agent 循环里加一个 await 就会暴露。
            await manager.wait_all()
            return result

    result = asyncio.run(run())
    assert json.loads(result.content)["status"] == "async_launched"
    first = provider.requests[0]
    assert first.messages[0].content == "之前聊的内容"            # 继承父对话
    assert first.messages[-1].content.startswith(FORK_BOILERPLATE_TAG)
    if loading == 'full':
        assert "Agent" in [item["name"] for item in first.tools]
    else:
        assert 'discover_tools' in [item['name'] for item in first.tools]
        assert 'Agent:' in first.system.environment  # Retained and discoverable.


def test_agent_tool_blocks_nested_calls(tmp_path):
    provider = FakeProvider([[TextDelta("x"), StreamEnd()]])
    catalog = load_catalog(tmp_path, user_dir=tmp_path / "nouser")
    tool = AgentTool(catalog, Manager(), lambda: make_host(provider, tmp_path))
    registry = new_default_registry(tmp_path)

    fork_child = Agent(provider, registry, "sys", origin="fork")
    forked = Conversation.from_messages(build_forked_messages([], "任务"))
    with active_agent(fork_child, forked):
        result = asyncio.run(tool.execute({"prompt": "p", "description": "d"}))
    assert result.is_error and result.code == "nested_agent_blocked" and "Fork 子 Agent" in result.content

    # 兜底闸：来源标记丢了，但对话里有 Boilerplate
    plain = Agent(provider, registry, "sys", origin="main")
    with active_agent(plain, forked):
        result = asyncio.run(tool.execute({"prompt": "p", "description": "d"}))
    assert result.is_error and result.code == "nested_agent_blocked"

    definition_child = Agent(provider, registry, "sys", origin="definition")
    with active_agent(definition_child, Conversation()):
        result = asyncio.run(tool.execute({"prompt": "p", "description": "d"}))
    assert result.is_error and "不能再启动 Agent" in result.content


def test_agent_tool_timeout_hands_over_to_background(tmp_path, monkeypatch):
    monkeypatch.setattr("codepulse.agent.agent_tool.AUTO_BACKGROUND_SECONDS", 0.05)
    provider = HeldProvider([[TextDelta("终于好了"), StreamEnd()]])
    catalog = load_catalog(tmp_path, user_dir=tmp_path / "nouser")
    manager = Manager()
    tool = AgentTool(catalog, manager, lambda: make_host(provider, tmp_path))

    async def run():
        result = await tool.execute({"prompt": "慢活", "description": "慢", "subagent_type": "general-purpose", "name": "slow"})
        payload = json.loads(result.content)
        task = manager.get(payload["task_id"])
        provider.release.set()          # 放行子 Agent，让它跑到结束
        await manager.wait_all()
        return payload, task

    payload, task = asyncio.run(run())
    assert payload["status"] == "timed_out_to_background"
    assert task.status is Status.COMPLETED and task.result == "终于好了"


def test_agent_tool_switches_model_through_the_host_factory(tmp_path):
    """角色定义里的 model 档位会换一个 provider；换不动就沿用父 provider。"""
    built: list[str] = []

    def factory(model: str):
        built.append(model)
        return FakeProvider([[TextDelta("小模型答的"), StreamEnd()]])

    write_agent(tmp_path, "tiny", "只读小活", description="小模型", model="haiku", disallowedTools=["write"])
    trusted = confirmed_catalog(tmp_path, user_dir=tmp_path / "nouser", name="tiny")
    catalog = trusted
    host = make_host(FakeProvider([[TextDelta("父模型答的"), StreamEnd()]]), tmp_path)
    host.provider_factory = factory
    tool = AgentTool(catalog, Manager(), lambda: host)

    result = asyncio.run(tool.execute({"prompt": "干活", "description": "小活", "subagent_type": "tiny"}))
    assert built == ["haiku"] and result.content == "小模型答的"

    # 调用参数优先于角色定义；inherit 不触发工厂
    built.clear()
    asyncio.run(tool.execute({"prompt": "干活", "description": "小活", "subagent_type": "tiny", "model": "opus"}))
    assert built == ["opus"]
    built.clear()
    asyncio.run(tool.execute({"prompt": "干活", "description": "小活", "subagent_type": "Explore"}))
    assert built == []

    # 工厂建不起来时沿用父 provider，而不是让整次委派失败
    def broken(model: str):
        raise RuntimeError("没有这个模型")

    host.provider_factory = broken
    result = asyncio.run(tool.execute({"prompt": "干活", "description": "小活", "subagent_type": "tiny"}))
    assert result.is_error is False and result.content == "父模型答的"


def test_agent_tool_reports_child_failure(tmp_path):
    provider = FakeProvider([[RuntimeError("子 Agent 崩了")]])
    catalog = load_catalog(tmp_path, user_dir=tmp_path / "nouser")
    tool = AgentTool(catalog, Manager(), lambda: make_host(provider, tmp_path))
    result = asyncio.run(tool.execute({"prompt": "p", "description": "d", "subagent_type": "general-purpose"}))
    assert result.is_error and result.code == "subagent_error" and "子 Agent 崩了" in result.content


# ── 后台任务管理 ──────────────────────────────────────────────


def test_manager_launch_completes_and_notifies(tmp_path):
    async def check():
        provider = FakeProvider([[TextDelta("结果"), StreamEnd(input_tokens=4, output_tokens=5)]])
        agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), origin="definition")
        manager = Manager()
        task_id = await manager.launch(agent, Conversation(), "w1", "任务")
        assert manager.get(task_id).status is Status.QUEUED
        assert await manager.subscribe_done().get() == task_id
        await manager.wait_all()
        task = manager.get(task_id)
        assert task.status is Status.COMPLETED and task.result == "结果"
        assert task.usage.input == 4 and task.usage.output == 5 and task.end_time > 0
        assert task_detail(task)["status"] == "completed" and task_row(task)["name"] == "w1"

    asyncio.run(check())


def test_manager_marks_failure_and_cancellation(tmp_path):
    async def check():
        manager = Manager()
        broken = Agent(FakeProvider([[RuntimeError("boom")]]), new_default_registry(tmp_path), "system", cwd=str(tmp_path), origin="definition")
        task_id = await manager.launch(broken, Conversation(), "", "会失败")
        await manager.wait_all()
        task = manager.get(task_id)
        assert task.status is Status.FAILED and isinstance(task.err, RuntimeError)
        assert "boom" in task_detail(task)["error"]

        provider = HeldProvider([[TextDelta("never"), StreamEnd()]])
        slow = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), origin="definition")
        stopped = await manager.launch(slow, Conversation(), "slow", "慢活")
        assert await manager.stop(stopped) is True
        await manager.wait_all()
        assert manager.get(stopped).status is Status.CANCELLED
        assert await manager.stop(stopped) is False      # 已终止，不能再停

    asyncio.run(check())


def test_manager_send_message_resumes_completed_task(tmp_path):
    async def check():
        provider = FakeProvider([[TextDelta("第一轮"), StreamEnd()], [TextDelta("第二轮"), StreamEnd()]])
        agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), origin="definition")
        manager = Manager()
        first = await manager.launch(agent, Conversation(), "worker", "先做这个")
        await manager.wait_all()

        with pytest.raises(TaskNotFound):
            await manager.send_message("nobody", "x")

        resumed = await manager.send_message("worker", "再列一下")
        assert resumed == first                      # 复用同一个 id
        await manager.wait_all()
        task = manager.get(first)
        assert task.status is Status.COMPLETED and task.result == "第二轮"
        assert any("再列一下" in (m.content or "") for m in task.conv.history)

        # 还在跑的任务不接受新消息
        held = HeldProvider([[TextDelta("x"), StreamEnd()]])
        busy = Agent(held, new_default_registry(tmp_path), "system", cwd=str(tmp_path), origin="definition")
        await manager.launch(busy, Conversation(), "busy", "长任务")
        with pytest.raises(TaskBusy):
            await manager.send_message("busy", "插一句")
        manager.cancel_all()
        await manager.wait_all()

    asyncio.run(check())


def test_manager_name_lookup_follows_latest_launch(tmp_path):
    async def check():
        provider = FakeProvider([[TextDelta("结果"), StreamEnd()]])
        agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), origin="definition")
        manager = Manager()
        first = await manager.launch(agent, Conversation(), "worker", "一")
        await manager.wait_all()
        second = await manager.launch(agent, Conversation(), "worker", "二")
        await manager.wait_all()
        # 同名后启动的覆盖弱引用
        assert manager.by_name("worker").id == second and second != first
        assert len(manager.list()) == 2

    asyncio.run(check())


def test_manager_cancel_all_and_empty_queue(tmp_path):
    async def check():
        provider = HeldProvider([[TextDelta("x"), StreamEnd()]])
        agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), origin="definition")
        manager = Manager()
        await manager.launch(agent, Conversation(), "", "一")
        manager.cancel_all()
        await manager.wait_all()
        assert all(task.status is not Status.RUNNING for task in manager.list())

    asyncio.run(check())


# ── 四个任务工具 ──────────────────────────────────────────────


def test_task_tools(tmp_path):
    async def check():
        provider = FakeProvider([[TextDelta("结果"), StreamEnd()]])
        agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), origin="definition")
        manager = Manager()
        listing, getter, stopper, sender = TaskListTool(manager), TaskGetTool(manager), TaskStopTool(manager), SendMessageTool(manager)
        assert all(tool.is_system for tool in (listing, getter, stopper, sender))
        assert listing.read_only and getter.read_only and not stopper.read_only

        assert json.loads((await listing.execute({})).content) == []
        task_id = await manager.launch(agent, Conversation(), "w1", "干活")
        await manager.wait_all()

        rows = json.loads((await listing.execute({})).content)
        assert rows[0]["id"] == task_id and rows[0]["status"] == "completed"
        detail = json.loads((await getter.execute({"task_id": task_id})).content)
        assert detail["result"] == "结果" and detail["name"] == "w1"
        assert (await getter.execute({"task_id": "nope"})).code == "task_not_found"
        assert (await stopper.execute({"task_id": task_id})).code == "task_not_running"

        payload = json.loads((await sender.execute({"name": "w1", "message": "再来一次"})).content)
        assert payload["status"] == "resumed" and payload["task_id"] == task_id
        await manager.wait_all()
        assert (await sender.execute({"name": "nobody", "message": "x"})).code == "task_not_found"
        assert (await getter.execute({"task_id": 1})).is_error          # 参数校验

    asyncio.run(check())


# ── 集成 ──────────────────────────────────────────────────────


def test_main_agent_calls_agent_tool_through_registry(tmp_path):
    """主 Agent 像调普通工具一样委派；子 Agent 看不到 Agent 工具。"""
    child_provider = FakeProvider([[TextDelta("子 Agent 的结论"), StreamEnd()]])
    catalog = load_catalog(tmp_path, user_dir=tmp_path / "nouser")
    manager = Manager()
    host = make_host(child_provider, tmp_path)
    registry = host.registry
    registry.register(AgentTool(catalog, manager, lambda: host))

    main_provider = FakeProvider([
        [ToolCallComplete("t1", "Agent", {"prompt": "探索项目", "description": "探索", "subagent_type": "Explore"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("主 Agent 收到结论"), StreamEnd()],
    ])
    conv = Conversation()
    conv.add_user("用子 Agent 看看")

    async def approve(request):
        return "allow_once"

    async def collect():
        agent = Agent(main_provider, registry, "system", cwd=str(tmp_path), permission_prompt=approve)
        return [event async for event in agent.run(conv, mode=PlanMode.NORMAL)]

    events = asyncio.run(collect())
    assert events[-1].done
    # 成功结果直接是正文，无 JSON 包装
    assert main_provider.requests[1].messages[-1].tool_results[0].content == "子 Agent 的结论"
    # 子 Agent 的工具列表里没有 Agent（全局禁止列表生效）
    assert "Agent" not in [item["name"] for item in child_provider.requests[0].tools]


def test_launch_fork_shares_the_subagent_base(tmp_path):
    provider = FakeProvider([[TextDelta("fork 文本"), StreamEnd(input_tokens=7, output_tokens=1)]])
    conv = Conversation()
    conv.add_user("渲染后的 SOP")
    events: asyncio.Queue = asyncio.Queue()

    async def run():
        return await launch_fork(ForkLaunchOpts(provider=provider, registry=new_default_registry(tmp_path), conversation=conv, allowed_tools=["read"], events=events, origin="skill", cwd=str(tmp_path)))

    assert asyncio.run(run()) == "fork 文本"
    # A forked Skill may update the plan only if its own manifest permits it.
    assert [item["name"] for item in provider.requests[0].tools] == ["read"]
    assert provider.requests[0].messages[0].content == "渲染后的 SOP"


def test_config_reads_background_switch(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "providers:\n  - name: t\n    protocol: openai\n    api_key: k\n    model: m\nenableSubAgentBackground: false\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.enable_subagent_background is False
    assert cfg.effective_enable_subagent_background() is False

    path.write_text("providers:\n  - name: t\n    protocol: openai\n    api_key: k\n    model: m\n", encoding="utf-8")
    assert load_config(path).effective_enable_subagent_background() is True

    path.write_text("providers:\n  - name: t\n    protocol: openai\n    api_key: k\n    model: m\nenableSubAgentBackground: 有时\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="enableSubAgentBackground"):
        load_config(path)


def test_shipped_example_role_parses(tmp_path):
    """仓库里的 security-reviewer 示例必须始终能解析——它就是用户的起点。"""
    example = Path(__file__).resolve().parents[1] / ".codepulse" / "agents" / "security-reviewer.md.example"
    definition = parse_definition(example.read_bytes(), str(example), Source.PROJECT)
    assert definition.name == "security-reviewer"
    assert definition.dont_ask is True and definition.permission_mode == "default"
    assert definition.max_turns == 20
    assert definition.disallowed_tools == ["Agent", "write", "edit", "run"]
    assert "安全审查" in definition.system_prompt
    # 示例文件的扩展名不是 .md，因此不会被自动加载
    catalog = load_catalog(example.parents[2], user_dir=tmp_path / "nouser")
    assert "security-reviewer" not in catalog.names()


# ── TUI 集成 ──────────────────────────────────────────────────


class TuiProvider:
    name = model = "offline"
    context_window = 100_000

    def __init__(self, reply: str = "好的") -> None:
        self.reply = reply
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        yield TextDelta(self.reply)
        yield StreamEnd(input_tokens=1, output_tokens=1)


def make_app(monkeypatch, tmp_path, provider, *, catalog=None, manager=None):
    from codepulse.tui.app import CodePulseApp

    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda config: provider)
    return CodePulseApp(
        [ProviderConfig("offline", "openai", "unused", "offline")],
        registry=new_default_registry(tmp_path),
        subagent_catalog=catalog or load_catalog(tmp_path, user_dir=tmp_path / "nouser"),
        task_mgr=manager or Manager(),
    )


async def submit(app, pilot, text):
    from codepulse.tui.app import InputArea

    app.query_one("#input", InputArea).load_text(text)
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()


def screen_text(app) -> str:
    """截图里空格被 Rich 写成 `&#160;`（不换行空格），还原成普通空格再断言。"""
    import html

    return html.unescape(app.export_screenshot()).replace("\xa0", " ")


def test_tui_registers_subagent_tools_and_commands(monkeypatch, tmp_path):
    async def run():
        app = make_app(monkeypatch, tmp_path, TuiProvider())
        names = [item["name"] for item in app.registry.definitions()]
        for expected in ("Agent", "TaskList", "TaskGet", "TaskStop", "SendMessage"):
            assert expected in names
        # 权限引擎认识这些元工具，不会判成「未知工具」
        assert app.permission_engine.check("Agent", {"prompt": "p"}).effect == "ask"
        assert app.permission_engine.check("TaskList", {}).effect == "allow"
        async with app.run_test(size=(110, 34)) as pilot:
            await submit(app, pilot, "/agents")
            screen = screen_text(app)
            assert "Explore" in screen and "Plan" in screen and "general-purpose" in screen
            await submit(app, pilot, "/tasks")
            assert "No background tasks." in screen_text(app)
    asyncio.run(run())


def test_tui_task_notification_lands_in_reminders(monkeypatch, tmp_path):
    async def run():
        provider = TuiProvider()
        manager = Manager()
        app = make_app(monkeypatch, tmp_path, provider, manager=manager)
        async with app.run_test(size=(110, 34)) as pilot:
            child = Agent(FakeProvider([[TextDelta("后台结论"), StreamEnd()]]), app.registry, "sys", cwd=str(tmp_path), origin="definition")
            task_id = await manager.launch(child, Conversation(), "w1", "后台任务")
            await manager.wait_all()
            await pilot.pause(0.1)
            reminders = app.context_runtime.take_reminders()
            assert any("<task-notification>" in text and "后台结论" in text for text in reminders)
            assert task_id in reminders[0]

            await submit(app, pilot, "/tasks")
            screen = screen_text(app)
            assert task_id in screen and "completed" in screen
            await submit(app, pilot, f"/task info {task_id}")
            assert "后台结论" in screen_text(app)
    asyncio.run(run())


def test_tui_cancel_task_command(monkeypatch, tmp_path):
    async def run():
        manager = Manager()
        app = make_app(monkeypatch, tmp_path, TuiProvider(), manager=manager)
        async with app.run_test(size=(110, 34)) as pilot:
            provider = HeldProvider([[TextDelta("never"), StreamEnd()]])
            child = Agent(provider, app.registry, "sys", cwd=str(tmp_path), origin="definition")
            task_id = await manager.launch(child, Conversation(), "slow", "慢活")
            await submit(app, pilot, f"/task cancel {task_id}")
            assert "已请求取消" in screen_text(app)
            await manager.wait_all()
            assert manager.get(task_id).status is Status.CANCELLED
    asyncio.run(run())
