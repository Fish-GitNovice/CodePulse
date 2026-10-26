import asyncio
from datetime import date

from codepulse.agent import Agent, PlanMode
from codepulse.conversation import Conversation
from codepulse.llm import Request, StreamEnd, TextDelta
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
    context_window = 10000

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


def test_reminders_are_wrapped_and_transient():
    reminder = system_reminder("  only this request  ")

    assert reminder == "<system-reminder>\nonly this request\n</system-reminder>"
    assert "规划模式" in plan_reminder(True)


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
        ).run(conversation, PlanMode.PLAN)]

    events = asyncio.run(collect())
    request = provider.requests[0]

    assert isinstance(request, Request)
    assert request.system.stable == "stable rules"
    assert "CodePulse 版本: v5" in request.system.environment
    assert "当前模型: model-x" in request.system.environment
    assert request.reminder.startswith("<system-reminder>")
    assert all("<system-reminder>" not in message.content for message in conversation.history)
    assert len(request.tools) == 14
    assert 'validate_file' in {tool['name'] for tool in request.tools}
    assert 'ask_user' in {tool['name'] for tool in request.tools}
    assert events[-1].done
