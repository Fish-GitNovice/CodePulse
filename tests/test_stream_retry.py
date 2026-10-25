"""Automatic stream retries: the wording must match what actually happens.

Three things used to be wrong and were reported from a screenshot:

* the counter was per *request*, so one turn could print ``第 3/3 次`` and then
  ``第 1/3 次`` again —— 看起来像"说好 3 次其实无限重试"；
* 上游 5xx 被写成"请求遇到网络错误"，把用户引去查代理/DNS；
* 重试耗尽后的最终错误仍然是 provider 那句"将自动重试"，与事实相反。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from codepulse.agent import Agent, STREAM_MAX_RETRIES
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete, ToolCallStart
from codepulse.llm.errors import NetworkError, RateLimitError, UpstreamError
from codepulse.tool import new_default_registry


class ScriptedProvider:
    """第 n 次 stream() 回放 scripts[n]；脚本里的异常直接抛出。"""

    name = model = "fake"
    context_window = 100_000

    def __init__(self, scripts: list[list]) -> None:
        self.scripts = scripts
        self.calls = 0

    async def stream(self, request):
        index = self.calls
        self.calls += 1
        for event in self.scripts[index]:
            if isinstance(event, Exception):
                raise event
            yield event


def run(tmp_path: Path, scripts: list[list], *, max_iterations: int = 25):
    conv = Conversation()
    conv.add_user("task")
    provider = ScriptedProvider(scripts)

    async def collect():
        async def approve(request):
            return "allow_once"

        agent = Agent(provider, new_default_registry(tmp_path), "system",
                      permission_prompt=approve, cwd=str(tmp_path),
                      max_iterations=max_iterations)
        return [event async for event in agent.run(conv)]

    return asyncio.run(collect()), provider


def notices(events) -> list[str]:
    return [event.notice for event in events if event.notice]


def error_of(events):
    for event in events:
        if event.err:
            return event.err
    return None


TOOL_ROUND = [TextDelta("准备读取"),
              ToolCallStart("a", "read"),
              ToolCallComplete("a", "read", {"path": "a.txt"}),
              StreamEnd(stop_reason="tool_calls")]


def test_retry_budget_is_shared_by_the_whole_turn(tmp_path):
    """一轮里的第二个请求不能把计数清零、从 1/3 重来。"""
    upstream = UpstreamError("上游返回 503：服务暂时不可用。")
    scripts = [[upstream], [upstream], [upstream], TOOL_ROUND, [upstream], [upstream]]
    events, provider = run(tmp_path, scripts)

    assert notices(events) == [
        f"上游服务暂时不可用，2 秒后自动重试（第 1/{STREAM_MAX_RETRIES} 次）…",
        f"上游服务暂时不可用，4 秒后自动重试（第 2/{STREAM_MAX_RETRIES} 次）…",
        f"上游服务暂时不可用，8 秒后自动重试（第 3/{STREAM_MAX_RETRIES} 次）…",
    ]
    # 3 次失败 + 1 次成功的工具轮 + 第 2 轮的 1 次失败 = 5 次请求。
    # 第 5 次失败时预算已用光，直接收场，不再冒出「第 4/3 次」或重置回「第 1/3 次」。
    assert provider.calls == 5
    err = error_of(events)
    assert err is not None
    assert "不再重试" in str(err)
    assert "已自动重试 3 次" in str(err)


def test_reason_line_separates_upstream_from_local_network(tmp_path):
    events, _ = run(tmp_path, [[UpstreamError("上游返回 529：服务暂时不可用。")]])
    assert notices(events)[0].startswith("上游服务暂时不可用")

    events, _ = run(tmp_path, [[NetworkError("OpenAI 连接失败：代理拒绝连接")]])
    assert notices(events)[0].startswith("网络连接失败")

    events, _ = run(tmp_path, [[RateLimitError("Anthropic 限流：429", retry_after=7.0)]])
    assert notices(events)[0] == f"请求被限流，7 秒后自动重试（第 1/{STREAM_MAX_RETRIES} 次）…"


def test_exhausted_retries_stop_promising_a_retry(tmp_path):
    upstream = UpstreamError("上游返回 503：服务暂时不可用。")
    events, provider = run(tmp_path, [[upstream] for _ in range(8)])

    assert provider.calls == STREAM_MAX_RETRIES + 1     # 首发 + 3 次重试
    assert len(notices(events)) == STREAM_MAX_RETRIES
    err = error_of(events)
    assert isinstance(err, UpstreamError)               # 类型保留，措辞不保留
    assert "不再重试" in str(err)
    assert "已自动重试 3 次" in str(err)


def test_a_failed_stream_that_already_emitted_is_not_replayed(tmp_path):
    """已经吐过内容的流不能重放，否则用户会看到两份半截回答。"""
    events, provider = run(tmp_path, [[TextDelta("半截"), NetworkError("boom")]])
    assert provider.calls == 1
    assert not notices(events)
    assert error_of(events) is not None


def test_retry_after_header_wins_over_backoff(tmp_path):
    events, _ = run(tmp_path, [[RateLimitError("限流", retry_after=12.0)]])
    assert "12 秒后自动重试" in notices(events)[0]


def test_post_tool_stall_recovers_without_re_running_the_tool(tmp_path):
    """工具成功后的跟流断掉（桌面空闲看门狗的场景）必须自动重试接上。

    图像生成这类长任务的结果已经在对话里：重试只是重放模型请求，绝不能
    判死整轮，更不能让工具重跑一遍。"""
    stall = UpstreamError(
        "模型接口连续 75 秒没有返回数据。本轮已完成的工具结果仍保留在对话中，"
        "发送新消息即可接着进行；也可以检查中转站状态、稍后再试或切换可用模型。")
    events, provider = run(tmp_path, [TOOL_ROUND, [stall],
                                      [TextDelta("图片已生成并保存。"), StreamEnd()]])

    assert provider.calls == 3                     # 工具轮 + 断掉的跟流 + 重试成功
    assert f"上游服务暂时不可用，2 秒后自动重试（第 1/{STREAM_MAX_RETRIES} 次）…" in notices(events)
    assert error_of(events) is None
    assert any(event.text == "图片已生成并保存。" for event in events)
