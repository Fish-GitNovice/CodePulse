import asyncio
from types import SimpleNamespace

import pytest

from codepulse.tui.app import CodePulseApp


@pytest.mark.parametrize('accept,compacting', [(True, False), (False, False), (True, True)])
def test_busy_submission_only_consumes_text_after_queue_acceptance(accept, compacting):
    draft = {'text': '补充要求'}
    received, notices = [], []
    def steer(text):
        received.append(text)
        return accept
    owner = SimpleNamespace(
        stream_task=object(), compacting=compacting,
        _active_agent=SimpleNamespace(steer=steer),
        query_one=lambda *args: SimpleNamespace(clear=lambda: draft.update(text='')),
        show_notice=notices.append)
    asyncio.run(CodePulseApp._submit(owner, SimpleNamespace(value=draft['text'])))
    assert draft['text'] == ('' if accept and not compacting else '补充要求')
    assert received == ([] if compacting else ['补充要求'])
    assert len(notices) == 1


def test_real_tui_accepts_followup_and_keeps_original_task(monkeypatch, tmp_path):
    from codepulse.tui.app import InputArea
    from test_tui_streaming import ControlledProvider, make_app
    from tui_wait import settle

    async def check():
        provider = ControlledProvider(reply='继续完成原任务。')
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(90, 30)) as pilot:
            await app._submit(InputArea.Submitted('原任务：整理一段说明'))
            assert await settle(pilot, lambda: provider.requests == 1)
            input_area = app.query_one('#input', InputArea)
            input_area.load_text('补充：用中文，继续原任务')
            await app._submit(InputArea.Submitted(input_area.text))
            assert input_area.text == ''
            provider.send_reply.set()
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None)
            users = [m.content for m in app.conversation.history if m.role == 'user' and not m.tool_results]
            assert users == ['原任务：整理一段说明', '补充：用中文，继续原任务']
            assert app.conversation.history[-1].content == '继续完成原任务。'
            assert app._active_agent is None
    asyncio.run(check())


def test_saved_delivery_notice_is_visible_in_tui_history():
    from codepulse.conversation import Conversation
    from codepulse.llm import Message
    from test_tui_streaming import _plain
    report = {'status': 'partial', 'delivery': {'artifacts': ['result.txt']},
              'unverified_operations': [{'tool': 'write', 'target': 'result.txt'}]}
    conversation = Conversation.from_messages([Message('user', '保存文件'),
        Message('assistant', '{"saved":true}', completion_report=report)])
    app = SimpleNamespace(conversation=conversation)
    blocks = CodePulseApp._history_blocks(app, 0)
    rendered = '\n'.join(_plain(block) for block in blocks)
    assert '{"saved":true}' in rendered
    assert 'result.txt' in rendered and '尚未验收' in rendered
