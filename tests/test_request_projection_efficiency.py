"""Preparation must avoid unnecessary work without changing model evidence."""
import asyncio
from copy import deepcopy
import subprocess
from unittest.mock import Mock

import pytest

from codepulse import agent as agent_module
from codepulse.agent import Agent
from codepulse.compact import new_session_runtime
from codepulse.compact.layer1 import deduplicate_results, offload_and_snip
from codepulse.conversation import Conversation
from codepulse.llm import ImageBlock, Message, StreamEnd, TextDelta, ThinkingBlock, ToolResultBlock, ToolUseBlock
from codepulse.llm.serialization import build_anthropic_messages, build_chat_completion_messages, build_openai_input
from codepulse.prompt import environment
from codepulse.tool import new_default_registry


def no_git_environment(monkeypatch):
    for name in ('GIT_DIR', 'GIT_WORK_TREE'):
        monkeypatch.delenv(name, raising=False)


def test_non_repository_does_not_spawn_git_or_claim_clean(tmp_path, monkeypatch):
    no_git_environment(monkeypatch)
    # Do not depend on whether an ancestor of the test directory is a repo.
    monkeypatch.setattr(environment, '_has_git_worktree', lambda _: False)
    probe = Mock(side_effect=AssertionError('unnecessary Git subprocess'))
    monkeypatch.setattr(environment.subprocess, 'run', probe)
    context = environment.gather_environment('v5', 'test', tmp_path)
    assert context.working_dir == str(tmp_path.resolve())
    assert context.git_status == '' and '工作区干净' not in context.render()
    probe.assert_not_called()


@pytest.mark.parametrize('git_marker', ['file', 'directory'])
def test_nested_repo_and_worktree_refresh_every_turn(tmp_path, monkeypatch, git_marker):
    no_git_environment(monkeypatch)
    marker = tmp_path / '.git'
    if git_marker == 'file':
        marker.write_text('gitdir: other-worktree', encoding='utf-8')
    else:
        marker.mkdir()
    child = tmp_path / 'project' / 'src'
    child.mkdir(parents=True)
    # subprocess.run also serves the mandatory binary filter-config probe.
    no_filters = subprocess.CompletedProcess([], 1, b'', b'')
    probe = Mock(side_effect=[no_filters, subprocess.CompletedProcess([], 0, b'', b''),
                              no_filters, subprocess.CompletedProcess([], 0, b'?? new.txt\n', b'')])
    monkeypatch.setattr(environment.subprocess, 'run', probe)
    assert environment.gather_environment('v5', 'test', child).git_status == '工作区干净'
    assert environment.gather_environment('v5', 'test', child).git_status == '1 个文件有改动'
    assert [call.args[0][1] for call in probe.call_args_list] == ['config', 'status'] * 2
    for call in probe.call_args_list[1::2]:
        assert call.kwargs['env']['GIT_OPTIONAL_LOCKS'] == '0'
        assert 0 < call.kwargs['timeout'] <= 2


def test_explicit_git_environment_is_not_mistaken_for_non_repository(tmp_path, monkeypatch):
    no_git_environment(monkeypatch)
    monkeypatch.setenv('GIT_DIR', str(tmp_path / 'external-metadata'))
    assert environment._has_git_worktree(str(tmp_path))


def test_git_disabled_does_not_even_scan_repository_markers(tmp_path, monkeypatch):
    monkeypatch.setattr(environment, '_has_git_worktree', Mock(side_effect=AssertionError('not needed')))
    assert environment.gather_environment('v5', 'test', tmp_path, include_git=False).git_status == ''


@pytest.mark.parametrize('allowed,denied,expected', [([], [], False), (['read'], [], True),
                                                   (['read'], ['read'], False)])
def test_agent_uses_filtered_tools_for_environment_probe(tmp_path, monkeypatch, allowed, denied, expected):
    requests = []
    class Provider:
        name = model = 'offline'
        context_window = 200000

        async def stream(self, request):
            requests.append(request)
            yield TextDelta('已核对。')
            yield StreamEnd()

    probe = Mock(wraps=environment.gather_environment)
    monkeypatch.setattr(agent_module, 'gather_environment', probe)
    agent = Agent(Provider(), new_default_registry(tmp_path), cwd=tmp_path,
                  allowed_tools=allowed, denied_tools=denied)
    async def run():
        return [event async for event in agent.run(Conversation([Message('user', '核对要求')]))]
    events = asyncio.run(run())
    assert events[-1].done and events[-1].outcome == 'answered'
    assert probe.call_count == 1 and probe.call_args.kwargs['include_git'] is expected
    assert len(requests) == 1


def test_agent_forwards_provider_reasoning_facts_into_environment(tmp_path, monkeypatch):
    """档位与窗口是事实，必须由 provider 传到环境块——链路断在 provider 处时模型只能编。"""
    requests = []

    class Provider:
        name = model = 'qwen3.6-flash'
        context_window = 262144
        reasoning_label = 'Max'

        async def stream(self, request):
            requests.append(request)
            yield TextDelta('推理强度是 Max。')
            yield StreamEnd()

    probe = Mock(wraps=environment.gather_environment)
    monkeypatch.setattr(agent_module, 'gather_environment', probe)
    agent = Agent(Provider(), new_default_registry(tmp_path), cwd=tmp_path)

    async def run():
        return [event async for event in agent.run(Conversation([Message('user', '我现在是什么推理强度')]))]

    asyncio.run(run())
    assert probe.call_args.kwargs['reasoning_label'] == 'Max'
    assert probe.call_args.kwargs['context_window'] == 262144
    system = requests[0].system.environment
    assert '推理强度: Max' in system
    assert '上下文窗口: 262144 tokens' in system


def test_environment_omits_reasoning_facts_the_provider_cannot_declare(tmp_path, monkeypatch):
    """测试替身没有这些属性时少两行而已，不能抛错、更不能编造档位。"""
    requests = []

    class Provider:
        name = model = 'offline'
        context_window = 200000

        async def stream(self, request):
            requests.append(request)
            yield TextDelta('已核对。')
            yield StreamEnd()

    monkeypatch.setattr(agent_module, 'gather_environment', Mock(wraps=environment.gather_environment))
    agent = Agent(Provider(), new_default_registry(tmp_path), cwd=tmp_path)

    async def run():
        return [event async for event in agent.run(Conversation([Message('user', '核对要求')]))]

    asyncio.run(run())
    system = requests[0].system.environment
    assert '推理强度' not in system
    assert '上下文窗口: 200000 tokens' in system


def read_pair(ident, payload):
    return [Message('assistant', '', tool_uses=[ToolUseBlock(ident, 'read', {'path': 'evidence.txt'})]),
            Message('user', '', tool_results=[ToolResultBlock(ident, payload)])]


@pytest.mark.parametrize('serialize', [build_anthropic_messages, build_chat_completion_messages, build_openai_input])
def test_spilling_preserves_source_protocol_state_and_images(tmp_path, serialize):
    image = ImageBlock('image/png', 'synthetic-image')
    signed = Message('assistant', '先查看证据', thinking_blocks=[ThinkingBlock('reason', 'signature')],
                     response_items=[{'type': 'reasoning', 'id': 'r1', 'encrypted_content': 'opaque'}])
    huge = 'begin\n' + '中间证据\n' * 24000 + 'final status: success'
    history = [signed, Message('user', '', images=[image]),
               Message('assistant', '', tool_uses=[ToolUseBlock('large', 'read', {'path': 'large.txt'})]),
               Message('user', '', tool_results=[ToolResultBlock('large', huge, image=image)])]
    original = deepcopy(history)
    runtime = new_session_runtime(tmp_path)
    projected, count = offload_and_snip(history, runtime)
    assert count == 1 and history == original
    assert projected[0] == signed and projected[1].images == [image]
    assert projected[-1].tool_results[0].image == image
    assert 'final status: success' in projected[-1].tool_results[0].content
    # Each wire protocol sees the same evidence without editing shared blocks.
    assert serialize(projected) == serialize(deepcopy(projected))
    assert history == original
    projected[-1].tool_results[0].content = 'only edit the projected replacement'
    assert history == original
    repeated, count = offload_and_snip(history, runtime)
    assert count == 0 and 'final status: success' in repeated[-1].tool_results[0].content
    assert len(list(runtime.tool_results_dir.iterdir())) == 1


def test_deduplication_does_not_mutate_or_leave_missing_evidence():
    text = 'authoritative evidence\n' * 600
    history = read_pair('first', text) + read_pair('second', text)
    original = deepcopy(history)
    projected = deduplicate_results(history)
    assert history == original
    assert projected[1].tool_results[0].content == text
    assert 'first' in projected[3].tool_results[0].content
    projected[3].tool_results[0].content = 'local edit'
    assert history == original
    # Once the first pair leaves history, the second must be full evidence.
    assert deduplicate_results(history[2:])[1].tool_results[0].content == text


def test_gather_environment_overlaps_with_aprepare_messages(tmp_path, monkeypatch):
    import threading

    entered_env = threading.Event()
    entered_prepare = threading.Event()
    both_concurrent = False

    class Provider:
        name = model = 'offline'
        context_window = 200000

        async def stream(self, request):
            yield TextDelta('完成。')
            yield StreamEnd()

    orig_gather = environment.gather_environment

    def slow_gather(*args, **kwargs):
        entered_env.set()
        if entered_prepare.wait(timeout=0.5):
            nonlocal both_concurrent
            both_concurrent = True
        return orig_gather(*args, **kwargs)

    monkeypatch.setattr(agent_module, 'gather_environment', slow_gather)
    agent = Agent(Provider(), new_default_registry(tmp_path), cwd=tmp_path)
    orig_aprepare = agent.context_manager.aprepare_messages

    async def tracked_aprepare(conv):
        if await asyncio.to_thread(entered_env.wait, 0.5):
            entered_prepare.set()
        return await orig_aprepare(conv)

    monkeypatch.setattr(agent.context_manager, 'aprepare_messages', tracked_aprepare)

    async def run():
        return [event async for event in agent.run(Conversation([Message('user', '测试并发')]))]

    events = asyncio.run(run())
    assert events[-1].done and events[-1].outcome == 'answered'
    assert both_concurrent
