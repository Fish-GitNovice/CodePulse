"""插入的补充必须「马上生效」：长工具不能让它在队列里干等。

回归的是这个场景：模型跑一个一分多钟的工具（视频生成 / 长测试），用户在中间插一句
「改成竖版」。改动前补充只在下一次迭代开头被读到，而这要等工具跑完——用户插的话在
一分钟里没有任何效果，页面上那条消息看着像没人管。

现在的口径：
1. 工具执行期间每 `STEERING_POLL_SECONDS` 看一眼插话缓冲；
2. 看到补充先给正在跑的这一步一个收尾窗口 `STEERING_INTERRUPT_GRACE`（毫秒级读操作
   能自己跑完，补充照旧在下一个步骤读到）；
3. 超过窗口就中止，把「被补充打断、可能留下半成品」写进工具结果，模型下一条请求
   同时收到补充原文（包装成 message-queue reminder）和这条中止说明；
4. 中止不是「这一步失败了」：失败样式只在真错误上用，用户插话导致的停止按提示显示。
"""
from __future__ import annotations

import asyncio
import time

import pytest

from codepulse.agent import STEERING_INTERRUPTED_NOTICE, ToolPhase
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.tool import Result
from test_backend_chain import Provider, agent_for


def slow_tool(agent, seconds, result=None, started=None):
    """把真实工具换成「跑很久」：这里要验的是打断时机，不是 shell 本身。

    `started` 用来把「补充在某一步正在执行时到达」这件事变成确定事件，而不是靠
    睡固定毫秒数——模型流式返回和工具启动之间那段耗时在不同机器上差很多，睡出来的
    时序会时而落在流式阶段（那走的是另一条路）。
    """
    async def run(call):
        if started is not None:
            started.set()
        await asyncio.sleep(seconds)
        return result or Result(f'{call.tool_name} 完成', False)
    agent._execute_with_project_rules = run


def drive(agent, conv, *, started, text='改成 B', delay=0.0):
    """等工具真的跑起来再提交补充，返回 (事件, SteerResult, 墙钟秒数)。"""
    async def run():
        async def submit():
            await started.wait()
            await asyncio.sleep(delay)
            return agent.steer(text)

        task = asyncio.create_task(submit())
        began = time.monotonic()
        events = [event async for event in agent.run(conv)]
        elapsed = time.monotonic() - began
        return events, await task, elapsed

    return asyncio.run(run())


def tools(events, phase=None):
    found = [event.tool for event in events if event.tool is not None]
    return [tool for tool in found if phase is None or tool.phase == phase]


def test_long_tool_gives_way_to_the_supplement_instead_of_blocking_it(tmp_path):
    provider = Provider([
        [ToolCallComplete('slow', 'run', {'command': 'python gen_video.py'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已按补充改成竖版。'), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider)
    started = asyncio.Event()
    slow_tool(agent, 30, started=started)
    conv = Conversation(); conv.add_user('生成一段视频')

    events, steered, elapsed = drive(agent, conv, started=started)

    assert steered, '补充必须被接收'
    # 30 秒的工具在收尾窗口后就被放下，用户不用等它跑完。
    assert elapsed < 10, elapsed

    ended = tools(events, ToolPhase.END)
    assert [event.result.code for event in ended] == ['user_steering_interrupted']
    assert STEERING_INTERRUPTED_NOTICE in ended[0].result.content

    # 下一条请求：补充原文（带引导包装）+ 中止说明，模型据此重新规划。
    assert len(provider.requests) == 2
    request = provider.requests[1]
    assert any('改成 B' in (message.content or '') and 'message-queue' in (message.content or '')
               for message in request.messages)
    assert '已中止' in request.reminder
    assert '以它为准' in request.reminder
    assert '核实' in request.reminder

    # 历史成对：tool_use 有 tool_result，且会话没有被中断掉。
    results = [block for message in conv.history for block in message.tool_results]
    assert [block.tool_use_id for block in results] == ['slow']
    assert conv.history[-1].content == '已按补充改成竖版。'

    # 顺序是 provider 的硬约束，不是排版偏好：tool_use 后面必须紧跟 tool_result，
    # 补充只能排在结果之后。反过来的话真实接口直接 400（"tool_calls must be
    # followed by tool messages"），单元测试却看不出来——插话一用就整轮失败。
    sent = provider.requests[1].messages
    call_at = next(i for i, message in enumerate(sent) if message.tool_uses)
    result_at = next(i for i, message in enumerate(sent) if message.tool_results)
    steering_at = next(i for i, message in enumerate(sent) if '改成 B' in (message.content or ''))
    assert call_at < result_at < steering_at, [message.role for message in sent]


def test_a_step_that_finishes_inside_the_window_is_not_killed(tmp_path):
    provider = Provider([
        [ToolCallComplete('quick', 'run', {'command': 'git status'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('顺手看了一眼状态，已按补充继续。'), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider)
    started = asyncio.Event()
    slow_tool(agent, 0.2, Result('干净的工作区', False), started=started)
    conv = Conversation(); conv.add_user('看一下仓库状态')

    events, steered, _ = drive(agent, conv, started=started)

    assert steered
    ended = tools(events, ToolPhase.END)
    assert [event.result.code for event in ended] == ['ok']
    assert ended[0].result.content == '干净的工作区'
    # 补充仍然在下一次请求里生效——只是不必为此杀掉一个马上就能跑完的步骤。
    assert any('改成 B' in (message.content or '') for message in provider.requests[1].messages)


def test_unstarted_steps_are_reported_instead_of_silently_dropped(tmp_path):
    provider = Provider([
        [ToolCallComplete('slow', 'run', {'command': 'python gen_video.py'}),
         ToolCallComplete('next', 'run', {'command': 'python encode.py'}),
         StreamEnd(stop_reason='tool_calls')],
        [TextDelta('两个步骤都按新要求重排。'), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider)
    started = asyncio.Event()
    slow_tool(agent, 30, started=started)
    conv = Conversation(); conv.add_user('生成并压制视频')

    events, steered, _ = drive(agent, conv, started=started)

    assert steered
    ended = tools(events, ToolPhase.END)
    assert [event.tool_id for event in ended] == ['slow', 'next']
    assert {event.result.code for event in ended} == {'user_steering_interrupted'}
    # 连没轮到的那一步也要在界面上出现（先 START 再 END），否则中止提示挂在空行上。
    assert [event.tool_id for event in tools(events, ToolPhase.START)] == ['slow', 'next']
    results = [block for message in conv.history for block in message.tool_results]
    assert [block.tool_use_id for block in results] == ['slow', 'next']


def test_interrupt_leaves_a_correction_rule_in_front_of_the_model(tmp_path):
    """补充被读到时，它优先于前文的结论——这条必须写在模型看得到的地方。"""
    provider = Provider([
        [ToolCallComplete('slow', 'run', {'command': 'python gen_video.py'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('好的。'), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider)
    started = asyncio.Event()
    slow_tool(agent, 30, started=started)
    conv = Conversation(); conv.add_user('生成一段视频')

    drive(agent, conv, started=started, text='不要横版，改成竖版 9:16')

    request = provider.requests[1]
    wrapped = [message.content for message in request.messages
               if message.content and '不要横版' in message.content]
    assert wrapped and '补充或修正' in wrapped[0] and '作废' in wrapped[0]
    assert '先读懂' in wrapped[0] or '先读懂' in request.reminder


@pytest.mark.parametrize('grace', [0.0, 0.2])
def test_grace_window_is_bounded_not_open_ended(tmp_path, monkeypatch, grace):
    """窗口可调，但不能退化成「永远等工具跑完」。"""
    monkeypatch.setattr('codepulse.agent.STEERING_INTERRUPT_GRACE', grace)
    provider = Provider([
        [ToolCallComplete('slow', 'run', {'command': 'python gen_video.py'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已改。'), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider)
    started = asyncio.Event()
    slow_tool(agent, 20, started=started)
    conv = Conversation(); conv.add_user('生成一段视频')

    events, steered, elapsed = drive(agent, conv, started=started)

    assert steered and elapsed < 15
    assert any(event.tool is not None and event.tool.result is not None
               and event.tool.result.code == 'user_steering_interrupted' for event in events)


class SlowWriter(Provider):
    """第一个请求慢慢吐正文（每 50ms 一个片段），第二个请求正常作答。

    生成期是插话唯一没有落点的地方：工具期有轮询、正文写完之后有续跑闸，但模型
    正在写的那几十秒里没人看缓冲。这里用慢流把那段窗口拉长到能被观测。
    """

    def __init__(self, chunks, delay=0.05, first=None):
        super().__init__([])
        self.chunks, self.delay = chunks, delay
        self.first = first or asyncio.Event()

    async def stream(self, request):
        from copy import deepcopy
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        if index:
            yield TextDelta('已按补充改成竖版 9:16。')
            yield StreamEnd()
            return
        for chunk in self.chunks:
            self.first.set()
            await asyncio.sleep(self.delay)
            yield TextDelta(chunk)
        yield StreamEnd()


def test_a_supplement_stops_a_long_generation_instead_of_waiting_it_out(tmp_path):
    """模型正写着长回复时插话：立刻停下，把已写的留着，带着补充重来。"""
    # token 间隔 20ms，小于 50ms 的轮询间隔：只把检查点写在「等超时」分支里的
    # 实现会一直取到事件、永远轮不到超时，于是整段写完（约 9 秒）才读补充。
    provider = SlowWriter([f'第{i}段正文。' for i in range(300)], delay=0.02)
    agent = agent_for(tmp_path, provider)
    conv = Conversation(); conv.add_user('写一份长报告')
    seen = provider.first

    async def run():
        async def submit():
            await seen.wait()
            await asyncio.sleep(0.05)
            return agent.steer('不要列表，改成表格')

        task = asyncio.create_task(submit())
        began = time.monotonic()
        events = [event async for event in agent.run(conv)]
        return events, await task, time.monotonic() - began

    events, steered, elapsed = asyncio.run(run())

    assert steered
    assert elapsed < 4, f'约 9 秒的正文不该被整段等完：{elapsed}'
    assert '第299段' not in conv.history[1].content, '后面那些段根本不该被生成'

    # 插入消息直接生效，不额外插入罐头通知或合成文本。
    assert not any(event.notice for event in events if event.notice)
    assert not any('收到补充要求' in (message.content or '') for message in conv.history)

    # 已经流出去的字不能凭空消失：它以 assistant 消息留在历史里，位置在补充之前。
    roles = [(message.role, message.content[:12]) for message in conv.history]
    assert roles[0] == ('user', '写一份长报告')
    assert roles[1][0] == 'assistant' and '第0段正文' in conv.history[1].content
    assert roles[2][0] == 'user' and '不要列表' in conv.history[2].content
    assert conv.history[-1].role == 'assistant' and '竖版' in conv.history[-1].content

    # 下一条请求带着补充原文（引导包装）——模型不是等这一轮结束才知道。
    assert len(provider.requests) == 2
    assert any('不要列表' in (message.content or '') and 'message-queue' in (message.content or '')
               for message in provider.requests[1].messages)


def test_a_generation_that_ends_inside_the_window_is_not_cut(tmp_path):
    """快说完的正文不必拦腰砍断：窗口内自然写完，正文原样保留，补充照常生效。

    以前这条路会把刚写完的正文换成一句罐头话（「收到补充要求…」）——用户看着
    一个字一个字出现的回复，只因为补充晚了半秒就整段消失。正文是模型真说过的
    话，也是下一轮修正时唯一的「原来怎么说的」依据。
    """
    provider = SlowWriter(['只剩', '一句'], delay=0.05)
    agent = agent_for(tmp_path, provider)
    conv = Conversation(); conv.add_user('写一句话')
    seen = provider.first

    async def run():
        async def submit():
            await seen.wait()
            return agent.steer('加个感叹号')
        task = asyncio.create_task(submit())
        events = [event async for event in agent.run(conv)]
        return events, await task

    events, steered = asyncio.run(run())

    assert steered
    body = [message.content for message in conv.history if message.role == 'assistant']
    assert any('只剩一句' in text for text in body), f'写完的正文不能被罐头话顶掉：{body}'
    assert any('加个感叹号' in (message.content or '') for message in provider.requests[1].messages)


def test_withdrawing_during_the_generation_lets_it_finish(tmp_path):
    """窗口期内撤回：缓冲空了，生成不该被无谓打断。"""
    provider = SlowWriter([f'第{i}段。' for i in range(20)], delay=0.05)
    agent = agent_for(tmp_path, provider)
    conv = Conversation(); conv.add_user('写点东西')
    seen = provider.first

    async def run():
        async def submit():
            await seen.wait()
            result = agent.steer('这条马上撤回')
            await asyncio.sleep(0.05)
            agent.unsteer(result.steering_id)

        # 必须和 agent.run 并发：seen 是在模型第一次吐字时才置位的。
        task = asyncio.create_task(submit())
        events = [event async for event in agent.run(conv)]
        await task
        return events

    asyncio.run(run())

    body = [message.content for message in conv.history if message.role == 'assistant']
    assert any('第19段' in text for text in body), '撤回之后正文应当自然写完'
    assert not any('这条马上撤回' in (message.content or '')
                   for message in provider.requests[-1].messages)


def test_empty_response_before_steering_emits_no_canned_placeholder(tmp_path):
    """补充到达时模型还没写出正文：直接读取补充继续，不注入罐头提示句。"""
    class EmptyBeforeSteer(Provider):
        async def stream(self, request):
            from copy import deepcopy
            index = len(self.requests)
            self.requests.append(deepcopy(request))
            if index == 0:
                agent.steer('直接用 MCP 连接器')
                yield StreamEnd()
            else:
                yield TextDelta('好的，已通过 MCP 连接器接入。')
                yield StreamEnd()

    provider = EmptyBeforeSteer([])
    agent = agent_for(tmp_path, provider)
    conv = Conversation(); conv.add_user('添加 REA')

    events = asyncio.run(_collect_events(agent, conv))
    full_text = ''.join(event.text for event in events if event.text)
    assert '收到补充要求' not in full_text
    assert not any(event.notice for event in events if event.notice)
    assert not any('收到补充要求' in (message.content or '') for message in conv.history)
    assert conv.history[-1].content == '好的，已通过 MCP 连接器接入。'


def test_steering_during_thinking_before_text_keeps_deepseek_chat_payload_valid(tmp_path):
    """模型仅输出 thinking 时被插话打断：历史保留思考，但发给 DeepSeek 的消息不能带无 tool_calls 的 content=None。"""
    from codepulse.llm import ThinkingBlock, ThinkingComplete, ThinkingDelta
    from codepulse.llm.serialization import build_chat_completion_messages

    seen = asyncio.Event()

    class ThinkingBeforeSteer(Provider):
        async def stream(self, request):
            from copy import deepcopy
            index = len(self.requests)
            self.requests.append(deepcopy(request))
            if index == 0:
                yield ThinkingDelta('先检查截图')
                yield ThinkingComplete('先检查截图')
                seen.set()
                await asyncio.sleep(0.05)
                yield StreamEnd()
            else:
                payload = build_chat_completion_messages(request.messages, include_reasoning=True)
                for msg in payload:
                    if msg.get('role') == 'assistant' and not msg.get('tool_calls'):
                        assert msg.get('content') is not None
                yield TextDelta('已结合新补充继续处理。')
                yield StreamEnd()

    provider = ThinkingBeforeSteer([])
    agent = agent_for(tmp_path, provider)
    conv = Conversation()
    conv.add_user('继续验收')

    async def run():
        async def submit():
            await seen.wait()
            return agent.steer('改成这种')

        task = asyncio.create_task(submit())
        events = [event async for event in agent.run(conv)]
        return events, await task

    events, steered = asyncio.run(run())
    assert steered
    assert not any(event.err for event in events)
    assert any(m.role == 'assistant' and not m.content and not m.tool_uses
               and m.thinking_blocks == [ThinkingBlock('先检查截图')] for m in conv.history)
    assert conv.history[-1].content == '已结合新补充继续处理。'


async def _collect_events(agent, conv):
    return [event async for event in agent.run(conv)]
