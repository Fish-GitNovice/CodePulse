"""Steering payloads and withdrawal survive real execution boundaries."""
from codepulse.agent.steering import SteeringInbox
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal
from codepulse.llm import ImageBlock, StreamEnd, TextDelta, ToolCallComplete
from test_agent_maturity import collect
from test_backend_chain import Provider, agent_for


def test_withdrawal_is_atomic_with_drain():
    inbox = SteeringInbox()
    first, second = inbox.submit('first'), inbox.submit('second')
    assert first.steering_id != second.steering_id
    assert inbox.withdraw(first.steering_id)
    assert [entry.identity for entry in inbox.drain_entries()] == [second.steering_id]
    assert not inbox.withdraw(second.steering_id)
    assert inbox.finish_if_empty()


def test_media_and_file_payload_survive_acceptance_before_checkpoint(tmp_path):
    journal = ExecutionJournal(tmp_path)
    conv = Conversation()
    conv.add_user('原任务')
    agent = agent_for(tmp_path)
    agent.execution_journal = journal
    agent.execution_id = journal.begin(conv.messages(), {})
    image = ImageBlock('image/png', 'eA==', 'example.png')
    accepted = agent.steer('补充文件', images=[image], attachment_context='video path and document text')
    assert accepted.steering_id
    restored, _ = ExecutionJournal(tmp_path).restore(agent.execution_id)
    message = restored.history[-1]
    assert message.steering_id == accepted.steering_id
    assert message.images == [image]
    assert message.attachment_context == 'video path and document text'
    assert agent.unsteer(accepted.steering_id)
    restored, _ = journal.restore(agent.execution_id)
    assert len(restored.history) == 1
    assert not agent.steering.pending


def test_supplement_replaces_stale_action_and_reaches_next_model_request_with_media(tmp_path):
    image = ImageBlock('image/png', 'eA==', 'example.png')
    accepted = []

    class SupplementedProvider(Provider):
        async def stream(self, request):
            if not self.requests:
                accepted.append(agent.steer('先看补充图，别读旧文件', images=[image],
                                            attachment_context='用户上传的视频：clip.mp4'))
            async for event in super().stream(request):
                yield event

    provider = SupplementedProvider([
        [ToolCallComplete('stale', 'read', {'path': 'old.txt'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已结合补充要求继续。'), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider)
    conv = Conversation()
    conv.add_user('完成原任务')
    emitted = collect(agent, conv)
    assert len(provider.requests) == 2
    reminder = next(message for message in provider.requests[1].messages if message.steering_id)
    assert '别读旧文件' in reminder.content and 'message-queue' in reminder.content
    assert reminder.images == [image]
    assert reminder.attachment_context == '用户上传的视频：clip.mp4'
    assert any(event.steering_id == accepted[0].steering_id and event.user_message for event in emitted)
    stale = [event.tool for event in emitted if event.tool and event.tool.tool_id == 'stale' and event.tool.result]
    assert stale and stale[-1].result.code == 'user_steering_pending'
    assert not any(message.turn_status == 'steering_pending' for message in conv.history)


def test_withdrawn_supplement_never_reaches_provider(tmp_path):
    agent = agent_for(tmp_path, Provider([[TextDelta('正常答复'), StreamEnd()]]))
    entry = agent.steer('不应被读取')
    assert agent.unsteer(entry.steering_id)
    conv = Conversation()
    conv.add_user('原问题')
    collect(agent, conv)
    assert all('不应被读取' not in message.content for message in agent.provider.requests[0].messages)
