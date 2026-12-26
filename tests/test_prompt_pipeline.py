import asyncio
from datetime import date

from codepulse.agent import Agent, PlanMode
from codepulse.conversation import Conversation
from codepulse.llm import Message, Request, StreamEnd, System, TextDelta, request_context
from codepulse.prompt import (
    Module,
    assemble_system,
    build_system_prompt,
    gather_environment,
    plan_reminder,
    system_reminder,
)
from codepulse.tool import new_default_registry


class RequestProvider:
    name = "test"
    model = "model-x"
    # 规划模式 21 个只读工具 + 环境与能力声明约 9.5k tokens，10k 窗口已贴到安全边界。
    context_window = 32768

    def __init__(self):
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        yield TextDelta("done")
        yield StreamEnd()


def test_system_modules_are_deterministic_and_priority_ordered():
    modules = [
        Module("later", 20, "later"),
        Module("empty", 15, "  "),
        Module("first", 10, " first "),
    ]

    assert assemble_system(modules) == "first\n\nlater"
    assert build_system_prompt("C:/other", model="other", provider="other") == build_system_prompt()


def test_runtime_environment_contains_current_round_context(tmp_path):
    environment = gather_environment("v5", "model-x", tmp_path)

    assert environment.working_dir == str(tmp_path.resolve())
    assert environment.platform
    assert environment.date == date.today().isoformat()
    assert environment.version == "v5"
    assert environment.model == "model-x"
    assert "工作目录:" in environment.render()
    assert "当前模型: model-x" in environment.render()


def test_runtime_environment_reports_reasoning_facts(tmp_path):
    rendered = gather_environment('v5', 'qwen3.6-flash', tmp_path, reasoning_label='Max',
                                  context_window=262144).render()

    assert '推理强度: Max' in rendered
    assert '上下文窗口: 262144 tokens' in rendered


def test_runtime_environment_does_not_invent_reasoning_facts(tmp_path):
    rendered = gather_environment('v5', 'model-x', tmp_path).render()

    assert '推理强度' not in rendered
    assert '上下文窗口' not in rendered


def test_reminders_are_wrapped_and_transient():
    reminder = system_reminder("  only this request  ")

    assert reminder == "<system-reminder>\nonly this request\n</system-reminder>"
    assert "规划模式" in plan_reminder(True)


def test_runtime_context_has_source_boundaries_without_replacing_user_material():
    original = [Message('user', '帮我把这段话改得自然一点。')]
    request = Request(messages=original, system=System('stable policy', '工作目录: C:/synthetic'),
                      reminder=system_reminder('plan only'))
    rendered = request_context(request)
    assert rendered.startswith('【应用运行上下文：不是用户原文】\n')
    assert rendered.index('工作目录: C:/synthetic') < rendered.index('【应用运行上下文结束】')
    assert '以上内容由应用自动附加，不是用户发送或粘贴的内容' in rendered
    assert '用户未提供待处理原文或附件' in rendered
    assert rendered.endswith(request.reminder)
    assert request.messages == original and original[0].content == '帮我把这段话改得自然一点。'
    assert request.system.environment == '工作目录: C:/synthetic'
    assert request_context(Request()) == ''
    assert request_context(Request(reminder='keep this reminder')) == 'keep this reminder'


def test_agent_builds_request_with_dynamic_environment_and_transient_reminder(tmp_path):
    provider = RequestProvider()
    conversation = Conversation()
    conversation.add_user("plan this")

    async def collect():
        return [event async for event in Agent(
            provider,
            new_default_registry(tmp_path),
            "stable rules",
            version="v5",
            cwd=tmp_path,
            tool_loading='full',
        ).run(conversation, PlanMode.PLAN)]

    events = asyncio.run(collect())
    request = provider.requests[0]

    assert isinstance(request, Request)
    assert request.system.stable == "stable rules"
    assert "CodePulse 版本: v5" in request.system.environment
    assert "当前模型: model-x" in request.system.environment
    assert request.reminder.startswith("<system-reminder>")
    assert all("<system-reminder>" not in message.content for message in conversation.history)
    # 规划模式只暴露只读工具；含 native-plan 引入的 update_plan、后台只读进程
    # read_process 以及 5 个只读 Git 查询（status/diff/log/branches/remotes）。
    assert len(request.tools) == 22
    tool_names = {tool['name'] for tool in request.tools}
    assert 'read_process' in tool_names
    assert {'git_status', 'git_diff', 'git_log', 'git_branches', 'git_remotes'} <= tool_names
    assert not tool_names & {'git_stage', 'git_unstage', 'git_commit', 'git_branch', 'git_switch',
                             'git_remote', 'git_fetch', 'git_pull', 'git_push', 'git_init', 'git_clone'}
    assert 'validate_file' in tool_names
    assert 'ask_user' in tool_names
    assert 'update_plan' in tool_names
    assert events[-1].done
