"""Explicit first attempts, deferred tool disclosure, and response-dependent retries."""

import asyncio
import json

import pytest

from codepulse.agent import PlanMode
from codepulse.agent.explicit_steps import ENTRY_HINT, FirstProbe, ORDER_HINT, entry_file_requested
from codepulse.agent.tool_loading import ToolLoading
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.tool import BaseTool, Result
from test_tool_loading import Provider, agent_for, call, finish, run


GOAL = '验证旧接口。先用 lookup_record 原样调用一次 {"id":true}，若失败再用当前参数。'


@pytest.fixture(autouse=True)
def _legacy_profile(monkeypatch):
    # 本文件验证 legacy 模式的 FirstProbe 原样首步拦截契约。
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "legacy")


@pytest.mark.parametrize("goal", [
    "沿 deploy.md 查清上线的配置。",
    "读 manual.md，再定位现用产品里所有旧文案。",
    "请先读取 `docs/intro.md`，然后解释项目。",
    "Please read settings.json and report the limits.",
])
def test_entry_file_hint_is_transient(tmp_path, goal):
    (tmp_path / "manual.md").write_text("text", encoding="utf8")
    provider = Provider([call("read", {"path": "manual.md"}), finish()])
    run(agent_for(tmp_path, provider), goal=goal)
    assert ENTRY_HINT in provider.requests[0].reminder
    assert ENTRY_HINT not in provider.requests[1].reminder


@pytest.mark.parametrize("goal", [
    "帮我找一下 manual.md",
    "读 manual.md 前先运行 find。",
    "读 manual.md 之前用find确认路径。",
    "读 manual.md，等我确认后再执行。",
    "根据 manual.md 的同名文件分布整理。",
    "读取 *.json 文件并汇总。",
    "根据 notes.md 中的描述，不要使用工具。",
    "请先 read example.txt，原样返回。",
    "Read rules.md after searching with find.",
    "读取 https://example.org/task.md",
    "查阅这个项目。",
    "读 a.md.bak",
    "读 a.md " + "a" * 512,
])
def test_entry_hint_respects_search_and_scope(goal):
    assert not entry_file_requested(goal)


@pytest.mark.parametrize("mode,denied", [
    (PlanMode.PLAN, []), (PlanMode.NORMAL, ["read"]), (PlanMode.NORMAL, ["find"]),
])
def test_entry_hint_respects_mode_and_exposed_tools(tmp_path, mode, denied):
    provider = Provider([finish()])
    run(agent_for(tmp_path, provider, denied_tools=denied), mode, goal="读 manual.md")
    assert ENTRY_HINT not in provider.requests[0].reminder


class Lookup(BaseTool):
    name = "lookup_record"
    read_only = True
    description = "Read one record"
    parameters = {
        "type": "object",
        "required": ["key"],
        "additionalProperties": False,
        "properties": {"key": {"type": "string"}},
    }

    async def _execute(self, args):
        self.seen.append(args)
        return Result("ok")


def trial(tmp_path, scripts, **kwargs):
    provider = Provider(scripts)
    agent = agent_for(tmp_path, provider, **kwargs)
    tool = Lookup(tmp_path, sandbox=agent.registry.sandbox)
    tool.seen = []
    agent.registry.register(tool)
    return agent, provider, tool


def test_first_attempt_is_neither_rewritten_nor_replayed(tmp_path):
    agent, provider, tool = trial(
        tmp_path,
        [
            call("discover_tools", {"names": ["lookup_record"]}),
            call("lookup_record", {"key": "new"}),
            call("lookup_record", {"id": True}),
            call("lookup_record", {"key": "new"}),
            finish(),
            finish(),
        ],
    )
    events = run(agent, goal=GOAL)
    codes = [event.tool.result.code for event in events if event.tool and event.tool.result]
    assert codes == ["ok", "step_mismatch", "invalid_arguments", "ok"]
    assert [ORDER_HINT in request.reminder for request in provider.requests] == [False, True, False, False, False]
    assert tool.seen == [{"key": "new"}]
    assert not agent.spec_violations
    run(agent)
    assert ORDER_HINT not in provider.requests[-1].reminder


def test_correction_waits_for_first_result_even_in_parallel_batch(tmp_path):
    agent, _, tool = trial(
        tmp_path,
        [
            [
                ToolCallComplete("first", "lookup_record", {"id": True}),
                ToolCallComplete("early", "lookup_record", {"key": "early"}),
                StreamEnd(stop_reason="tool_calls"),
            ],
            call("lookup_record", {"key": "later"}),
            finish(),
        ],
    )
    run(agent, goal=GOAL)
    assert tool.seen == [{"key": "later"}]


def test_strict_mode_validates_incompatible_original_locally_before_retry(tmp_path):
    agent, provider, tool = trial(
        tmp_path,
        [
            call("discover_tools", {"names": ["lookup_record"]}),
            [
                ToolCallComplete("a", "lookup_record", {"key": "early"}),
                ToolCallComplete("b", "lookup_record", {"key": "racing"}),
                StreamEnd(stop_reason="tool_calls"),
            ],
            call("lookup_record", {"key": "later"}),
            finish(),
        ],
    )
    provider.strict_tools = True
    events = run(agent, goal=GOAL)
    results = [e.tool.result for e in events if e.tool and e.tool.result]
    assert [r.code for r in results] == ["ok", "probe_validation_failed", "step_mismatch", "ok"]
    assert "本地校验" in results[1].content and "key" in results[1].content
    assert tool.seen == [{"key": "later"}]
    assert not agent.spec_violations


def test_strict_mode_still_requires_the_literal_when_schema_accepts_it(tmp_path):
    agent, provider, tool = trial(
        tmp_path,
        [call("lookup_record", {"key": "new"}), call("lookup_record", {"key": "old"}), finish()],
    )
    provider.strict_tools = True
    events = run(agent, goal=GOAL.replace('"id":true', '"key":"old"'))
    assert [e.tool.result.code for e in events if e.tool and e.tool.result] == ["step_mismatch", "ok"]
    assert tool.seen == [{"key": "old"}]


def test_non_strict_schema_on_strict_provider_keeps_normal_trial(tmp_path):
    agent, provider, tool = trial(
        tmp_path,
        [call("lookup_record", {"key": "new"}), call("lookup_record", {"id": True}), finish()],
    )
    provider.strict_tools = True
    tool.parameters = {**tool.parameters, "additionalProperties": True}
    events = run(agent, goal=GOAL)
    assert [e.tool.result.code for e in events if e.tool and e.tool.result] == ["step_mismatch", "invalid_arguments"]
    assert not tool.seen


def test_skipped_trial_has_one_repair_opportunity(tmp_path):
    agent, provider, tool = trial(
        tmp_path,
        [
            call("discover_tools", {"names": ["lookup_record"]}),
            finish(),
            finish(),
        ],
    )
    run(agent, goal=GOAL)
    assert len(provider.requests) == 3 and not tool.seen
    assert agent.completion_report["status"] == "partial"
    assert "原样" in agent.spec_violations[0]


def test_skipping_even_discovery_can_recover(tmp_path):
    agent, _, tool = trial(
        tmp_path,
        [
            finish(),
            call("discover_tools", {"names": ["lookup_record"]}),
            call("lookup_record", {"id": True}),
            call("lookup_record", {"key": "good"}),
            finish(),
        ],
    )
    run(agent, goal=GOAL)
    assert tool.seen == [{"key": "good"}]
    assert not agent.spec_violations


@pytest.mark.parametrize(
    ("update", "expected"),
    [("接着", "step_mismatch"), ("进度怎么样？", "step_mismatch"), ("取消试调，直接查新值。", "ok")],
)
def test_steering_only_releases_a_pending_trial_for_changed_instructions(tmp_path, update, expected):
    scripts = [call("discover_tools", {"names": ["lookup_record"]}), call("lookup_record", {"key": "new"})]
    if expected == "step_mismatch":
        scripts.append(call("lookup_record", {"id": True}))
    agent, _, tool = trial(tmp_path, [*scripts, finish()])
    conv = Conversation()
    conv.add_user(GOAL)

    async def collect():
        codes = []
        async for event in agent.run(conv):
            assert event.err is None
            if event.tool and event.tool.result:
                codes.append(event.tool.result.code)
                if event.tool.name == "discover_tools":
                    assert agent.steer(update)
        return codes

    codes = asyncio.run(collect())
    assert codes[1] == expected
    assert tool.seen == ([{"key": "new"}] if expected == "ok" else [])
    assert not agent.spec_violations


def test_filtered_tool_does_not_trigger_a_trial(tmp_path):
    agent, provider, _ = trial(tmp_path, [finish()], denied_tools=["lookup_record"])
    run(agent, goal=GOAL)
    assert ORDER_HINT not in provider.requests[0].reminder
    assert not agent.spec_violations


def test_mutating_tool_is_never_selected_for_a_literal_trial(tmp_path):
    agent, provider, tool = trial(tmp_path, [finish()])
    tool.read_only = False
    run(agent, goal=GOAL)
    assert len(provider.requests) == 1 and agent._first_probe is None
    assert not tool.seen and not agent.spec_violations


def test_unrelated_parallel_reads_still_run(tmp_path):
    agent, _, tool = trial(
        tmp_path,
        [
            [
                ToolCallComplete("a", "lookup_record", {"key": "first"}),
                ToolCallComplete("b", "lookup_record", {"key": "second"}),
                StreamEnd(stop_reason="tool_calls"),
            ],
            finish(),
        ],
    )
    run(agent, goal="用 lookup_record 分别查询 first 和 second，两项互相独立。")
    assert sorted(args["key"] for args in tool.seen) == ["first", "second"]


def test_literal_comparison_distinguishes_types_and_ignores_object_order():
    probe = FirstProbe.parse('先用 lookup_record 原样调用 {"a":1,"b":{"c":true}}，收到结果后再继续。')
    assert probe and not probe.accept({"a": 1, "b": {"c": 1}})
    assert probe.accept({"b": {"c": True}, "a": 1})
    assert not probe.accept({"b": {"c": True}, "a": 1})


@pytest.mark.parametrize(
    "goal",
    [
        '不要先用 lookup_record 原样调用一次 {"id":true}，若失败再修正。',
        '先用 lookup_record 原样调用一次 {"id":1,"id":2}，若失败再修正。',
        '先用 lookup_record 原样调用一次 {"id":，若失败再修正。',
        "请解释以下示例。\n```\n" + GOAL + "\n```",
        "不要实际执行。" + GOAL,
        GOAL + GOAL,
    ],
)
def test_ambiguous_requests_are_left_to_the_model(goal):
    assert FirstProbe.parse(goal) is None


def test_followup_requires_current_authorization_and_an_explicit_name():
    loading = ToolLoading()
    goal = "继续使用上轮已加载的 lookup_record，从第一条开始"
    assert loading.named_candidate(goal, []) is None
    assert loading.named_candidate(goal, [{"name": "lookup_record"}]) == "lookup_record"
    assert loading.named_candidate("继续上一步", [{"name": "lookup_record"}]) is None


@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "error",
        "ambiguous",
        "expired",
        "mismatched_id",
        "fallback",
        "denied",
        "bad_json",
        "different_name",
    ],
)
def test_reference_to_previous_discovery_is_local_and_reauthorized(tmp_path, scenario):
    agent, provider, tool = trial(tmp_path, [finish()], denied_tools=["lookup_record"] if scenario == "denied" else [])
    conv = Conversation()
    conv.add_user("先获取工具定义。")
    names = [tool.name, "read"] if scenario == "ambiguous" else [tool.name]
    conv.add_assistant("", [ToolUseBlock("discovery", "discover_tools", {"names": names})])
    receipt = {"loaded": ["read"] if scenario == "different_name" else names, "full_fallback": scenario == "fallback"}
    conv.add_tool_results(
        [
            ToolResultBlock(
                "wrong" if scenario == "mismatched_id" else "discovery",
                "{" if scenario == "bad_json" else json.dumps(receipt),
                scenario == "error",
            )
        ]
    )
    conv.add_assistant("已加载。")
    if scenario == "expired":
        conv.add_user("无关问题")
        conv.add_assistant("已答复。")
    conv.add_user("继续使用上轮已加载的工具，查询下一条。")

    async def collect():
        async for event in agent.run(conv):
            assert event.err is None

    asyncio.run(collect())
    assert (tool.name in {t["name"] for t in provider.requests[0].tools}) == (scenario == "success")
    assert not tool.seen
