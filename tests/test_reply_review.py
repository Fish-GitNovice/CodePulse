import asyncio
import json

import pytest

from codepulse.agent import Agent
from codepulse.agent.reply_review import apply_suffix, needs_review, review_reply, review_visible_chars, TAIL_CHARS
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, TextComplete, ToolCallComplete
from codepulse.llm.errors import NetworkError, RateLimitError
from codepulse.tool import new_default_registry


class Provider:
    name = 'synthetic'
    model = 'synthetic'
    context_window = 200000

    def __init__(self, scripts):
        self.scripts = scripts
        self.requests = []
        self.closed = False

    async def stream(self, request):
        script = self.scripts[len(self.requests)]
        self.requests.append(request)
        try:
            for event in script:
                if isinstance(event, BaseException):
                    raise event
                yield event
        finally:
            self.closed = True


def reviewer(suffix):
    return Provider([[TextDelta(json.dumps({'suffix': suffix}, ensure_ascii=False)), StreamEnd()]])


def collect(tmp_path, main, review, user='你都知道些什么', *, system='stable policy'):
    conv = Conversation([Message('user', user)])
    agent = Agent(main, new_default_registry(tmp_path), system, reply_review_provider=review)

    async def run():
        return [event async for event in agent.run(conv)]

    return agent, conv, asyncio.run(run())


@pytest.mark.parametrize('draft,suffix,user,expected', [
    ('你好！我是 CodePulse。有什么可以帮你的吗？', '我是 CodePulse。有什么可以帮你的吗？', '你好', '你好！'),
    ('能解释概念。你想做什么，直接说就行。', '你想做什么，直接说就行。', '你会什么', '能解释概念。'),
    ('请提供原文。', '', '帮我润色这段话', '请提供原文。'),
    ('你好。', '你好。', '你好', None),
    ('正常答案。', '改写全部内容。', '问题', None),
    ('说明：\n```text\n直接说就行\n```', '直接说就行\n```', '给代码', None),
    ('说明：\n> 有需要直接说。', '有需要直接说。', '分析引文', None),
    ('说明：“有需要直接说。”', '有需要直接说。”', '分析引文', None),
    ('说明：“有需要直接说。', '有需要直接说。', '分析引文', None),
    ('说明：`有需要直接说`', '有需要直接说`', '给示例', None),
    ('文案：有需要直接说。', '有需要直接说。', '只给文案：有需要直接说。', None),
    ('答案。' + '尾'*385, '尾'*385, '问题', None),
    # 删掉邀约尾话后不能留下连接用的逗号——它连接的对象已经被删了。
    ('深度思考已开启，最长可处理 128K，有什么可以帮你的吗？', '有什么可以帮你的吗？',
     '我现在是什么推理强度', '深度思考已开启，最长可处理 128K'),
    # 审校模型按新策略把前置连接标点一起返回时，结果必须一致。
    ('深度思考已开启，最长可处理 128K，有什么可以帮你的吗？', '，有什么可以帮你的吗？',
     '我现在是什么推理强度', '深度思考已开启，最长可处理 128K'),
    ('结论：A、B，有什么可以帮你的吗？', '有什么可以帮你的吗？', '列一下结论', '结论：A、B'),
    # 句末标点是合法结尾，不能跟着一起剥；问身份时结尾那句询问属于自我介绍的组成部分，不删。
    ('我是 CodePulse。有什么要处理的吗？', '有什么要处理的吗？', '你是谁', '我是 CodePulse。有什么要处理的吗？'),
    ('答案是 42。有什么可以帮你的吗？', '有什么可以帮你的吗？', '答案是多少', '答案是 42。'),
    # 引文与代码块保持逐字不变，只去掉外侧悬挂的逗号。
    ('说明：“有需要直接说”，有什么可以帮你的吗？', '有什么可以帮你的吗？', '分析引文',
     '说明：“有需要直接说”'),
    ('代码：```text\nx\n```，有什么可以帮你的吗？', '有什么可以帮你的吗？', '给代码',
     '代码：```text\nx\n```'),
    # 剥完只剩标点等于删掉整个回答，必须拒绝。
    ('，有什么可以帮你的吗？', '有什么可以帮你的吗？', '问题', None),
    # 用户只问身份时，紧接名字的那句身份说明就是回答主体，不能当尾巴删掉，
    # 否则回答从“我是谁”退化成“我叫什么”。
    ('我是 CodePulse，一个跑在你本机的 AI 助手。', '，一个跑在你本机的 AI 助手。', '你是谁',
     '我是 CodePulse，一个跑在你本机的 AI 助手。'),
    ('我是 CodePulse，一个跑在你本机的 AI 助手。', '一个跑在你本机的 AI 助手。', '你是谁',
     '我是 CodePulse，一个跑在你本机的 AI 助手。'),
    # 身份说明、能力概括和结尾询问都是自我介绍的组成部分，护栏整段护住；
    # 能力句之后的营销邀约照常删。
    ('我是 CodePulse，一个跑在你本机的 AI 助手。可以帮你写作和翻译。', '可以帮你写作和翻译。', '你是谁',
     '我是 CodePulse，一个跑在你本机的 AI 助手。可以帮你写作和翻译。'),
    ('我是 CodePulse，一个跑在你本机的 AI 助手。有需要随时找我。', '有需要随时找我。', '你是 CodePulse 吗',
     '我是 CodePulse，一个跑在你本机的 AI 助手。'),
    # 能力概括和结尾询问被整段当邀约删时退回原稿。
    ('我是 CodePulse。写代码、查资料都能交给我。有什么想让我做的吗？',
     '写代码、查资料都能交给我。有什么想让我做的吗？', '你是谁',
     '我是 CodePulse。写代码、查资料都能交给我。有什么想让我做的吗？'),
    # 结尾询问单独被当邀约删也不行。
    ('我是 CodePulse。有什么想让我做的吗？', '有什么想让我做的吗？', '你是谁',
     '我是 CodePulse。有什么想让我做的吗？'),
    # 询问之后的营销承诺照常删，自我介绍保留。
    ('我是 CodePulse。写代码、查资料都能交给我。有什么想让我做的吗？有需要随时找我。',
     '有需要随时找我。', '你是谁',
     '我是 CodePulse。写代码、查资料都能交给我。有什么想让我做的吗？'),
    # 护栏只在问身份时生效，正文里出现“助手”不等于回答主体。
    ('这个助手会记录日志。有需要随时找我。', '有需要随时找我。', '解释一下这个日志', '这个助手会记录日志。'),
])
def test_only_exact_bounded_unprotected_suffix_can_be_deleted(draft, suffix, user, expected):
    assert apply_suffix(draft, suffix, user) == expected


def test_identity_guard_follows_current_request_not_history():
    draft = '我是 CodePulse，一个跑在你本机的 AI 助手。'
    suffix = '一个跑在你本机的 AI 助手。'
    # 传了 latest_user 就按当前这轮判断：历史里问过身份，不能否决后来的裁剪。
    assert apply_suffix(draft, suffix, '你是谁\n解释一下这个报错',
                        latest_user='解释一下这个报错') == '我是 CodePulse'
    # 不传则退回全量 user_text 判断，宁可少删一条尾巴也不删掉身份说明。
    assert apply_suffix(draft, suffix, '你是谁\n解释一下这个报错') == draft


def test_identity_intro_survives_end_to_end_review(tmp_path):
    intro = '我是 CodePulse。写代码、处理文档、查资料都能直接交给我。有什么想让我做的吗？'
    main = Provider([[TextDelta(intro + '有需要随时找我，包在我身上！'), StreamEnd()]])
    agent, conv, events = collect(tmp_path, main, reviewer('有需要随时找我，包在我身上！'), '你是谁')
    assert agent.reply_review_status == 'trimmed'
    assert conv.history[-1].content == intro
    assert '有什么想让我做的吗' in ''.join(event.text for event in events)


def test_reviewer_trimming_capability_or_question_keeps_full_intro(tmp_path):
    draft = '我是 CodePulse。写代码、处理文档、查资料都能直接交给我。有什么想让我做的吗？'
    main = Provider([[TextDelta(draft), StreamEnd()]])
    # 审校模型沿旧习惯把能力概括和结尾询问当邀约整段删：护栏退还原稿，记为 accepted
    # 而非 invalid，避免给用户弹一条“审校失败”通知。
    agent, conv, events = collect(
        tmp_path, main, reviewer('写代码、处理文档、查资料都能直接交给我。有什么想让我做的吗？'), '你是谁')
    assert agent.reply_review_status == 'accepted'
    assert conv.history[-1].content == draft
    assert not any(event.notice_kind == 'reply_review' for event in events)


def test_reviewer_deleting_the_identity_clause_keeps_original_without_alerting(tmp_path):
    draft = '我是 CodePulse，一个跑在你本机的 AI 助手。有需要随时找我。'
    main = Provider([[TextDelta(draft), StreamEnd()]])
    # 审校模型把身份说明连同尾巴整段当邀约返回：护栏退还原稿，记为 accepted 而非
    # invalid，避免给用户弹一条“审校失败”通知。
    agent, conv, events = collect(tmp_path, main, reviewer('，一个跑在你本机的 AI 助手。有需要随时找我。'), '你是谁')
    assert agent.reply_review_status == 'accepted'
    assert conv.history[-1].content == draft
    assert not any(event.notice_kind == 'reply_review' for event in events)


def test_main_chain_withholds_suffix_and_persists_only_reviewed_text(tmp_path):
    draft = '能解释概念。你想做什么，直接说就行。'
    main = Provider([[TextDelta(draft), TextComplete(),
                      StreamEnd(input_tokens=20, output_tokens=10, usage_available=True,
                                response_items=[{'type': 'message', 'text': draft}])]])
    review = reviewer('你想做什么，直接说就行。')
    agent, conv, events = collect(tmp_path, main, review)
    assert ''.join(event.text for event in events) == '能解释概念。'
    assert all('直接说' not in event.text for event in events)
    assert conv.history[-1].content == '能解释概念。'
    assert conv.history[-1].response_items == []
    assert conv.history[-1].turn_status == 'answered'
    assert agent.reply_review_status == 'trimmed'
    assert review.requests[0].tools == []
    assert review.requests[0].max_output_tokens == 1024
    assert review.requests[0].managed_retries
    assert len(conv.history) == 2
    assert conv._anchor_input_tokens == 30  # Review is a separate usage event, not this anchor.
    assert events[-1].done


def test_long_body_streams_while_final_tail_waits_for_review(tmp_path):
    body, tail = '正文。'*300, '有需要直接说。'
    main = Provider([[TextDelta(body), TextDelta(tail), StreamEnd()]])
    review = reviewer(tail)
    conv = Conversation([Message('user', '解释这个概念')])
    agent = Agent(main, new_default_registry(tmp_path), 'policy', reply_review_provider=review)

    async def run():
        events = []
        before_review = ''
        async for event in agent.run(conv):
            if event.text and not review.requests:
                before_review += event.text
            events.append(event)
        assert len(before_review) >= len(body)-TAIL_CHARS
        assert tail not in before_review
        return events

    events = asyncio.run(run())
    assert ''.join(event.text for event in events) == body
    assert conv.history[-1].content == body


@pytest.mark.parametrize('script', [
    [TextDelta('{"suffix":"wrong substring"}'), StreamEnd()],
    [TextDelta('not json'), StreamEnd()],
    [TextDelta('{"suffix":""}'), StreamEnd(stop_reason='length')],
    [ToolCallComplete('bad', 'write', {'path': 'never.txt', 'content': 'bad'}), StreamEnd(stop_reason='tool_calls')],
    [ValueError('synthetic failure')],
])
def test_bad_review_keeps_original_and_is_not_reported_as_passed(tmp_path, script):
    draft = '原始回复。有需要随时找我。'
    main = Provider([[TextDelta(draft), StreamEnd()]])
    agent, conv, events = collect(tmp_path, main, Provider([script]))
    assert conv.history[-1].content == ''.join(event.text for event in events) == draft
    assert agent.reply_review_status in {'invalid', 'unavailable'}
    assert any(event.notice_kind == 'reply_review' for event in events)
    assert not (tmp_path/'never.txt').exists()


def test_review_deadline_closes_stream_without_retries(monkeypatch):
    import codepulse.agent.reply_review as module

    class Slow(Provider):
        async def stream(self, request):
            self.requests.append(request)
            try:
                await asyncio.Event().wait()
                yield StreamEnd()
            finally:
                self.closed = True

    monkeypatch.setattr(module, 'REVIEW_TIMEOUT', 0.01)
    provider = Slow([])
    result = asyncio.run(review_reply(provider, [Message('user', '你好')], '你好。'))
    assert result.status == 'unavailable' and result.error_type == 'TimeoutError'
    assert len(provider.requests) == 1 and provider.closed


def test_cancellation_propagates_instead_of_becoming_review_failure():
    provider = Provider([[asyncio.CancelledError()]])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(review_reply(provider, [Message('user', '你好')], '你好。'))


def test_json_contract_skips_prose_review(tmp_path):
    main = Provider([[TextDelta('{"text":"有需要直接说。"}'), StreamEnd()]])
    review = Provider([])
    _, conv, events = collect(tmp_path, main, review, '只输出JSON：{"text":"有需要直接说。"}')
    assert review.requests == []
    assert json.loads(conv.history[-1].content) == {'text': '有需要直接说。'}
    assert not any(event.err for event in events)


@pytest.mark.parametrize('profile', ['legacy', 'slim'])
def test_tool_rounds_keep_stable_policy_and_refresh_reminder_periodically(tmp_path, monkeypatch, profile):
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', profile)
    from codepulse.prompt import build_system_prompt
    (tmp_path/'a.txt').write_text('synthetic', encoding='utf-8')
    main = Provider([
        [TextDelta('读取资料。'), ToolCallComplete('r1', 'read', {'path': 'a.txt'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('文件内容为 synthetic。直接说你还想做什么。'), StreamEnd()],
    ])
    review = reviewer('直接说你还想做什么。')
    _, conv, events = collect(tmp_path, main, review, '读取 a.txt', system=build_system_prompt())
    assert len(main.requests) == 2 and len(review.requests) == 1
    assert ('【当前回复要求】' in main.requests[0].reminder) == (profile == 'legacy')
    # The full rule stays in the stable prompt; the runtime refresh is periodic.
    assert '【当前回复要求】' not in main.requests[1].reminder
    assert all('【沟通方式】' in request.system.stable for request in main.requests)
    assert all('【当前回复要求】' not in message.content for message in conv.history)
    assert conv.history[-1].content == '文件内容为 synthetic。'
    assert ''.join(event.text for event in events) == '读取资料。文件内容为 synthetic。'


def test_interrupted_stream_keeps_partial_text_consistent_with_history(tmp_path):
    main = Provider([[TextDelta('partial text'), ValueError('interrupted stream')]])
    review = Provider([])
    _, conv, events = collect(tmp_path, main, review)
    assert ''.join(event.text for event in events) == conv.history[-1].content == 'partial text'
    assert conv.history[-1].turn_status == 'failed'
    assert review.requests == []


def test_review_cannot_retract_already_streamed_body(tmp_path):
    draft = '正文。'*400 + '有需要随时找我。'
    main = Provider([[TextDelta(draft), StreamEnd()]])
    review = reviewer(draft[3:])
    agent, conv, events = collect(tmp_path, main, review)
    assert agent.reply_review_status == 'invalid'
    assert ''.join(event.text for event in events) == conv.history[-1].content == draft


def test_forced_reasoning_budget_is_not_replaced_with_tiny_chat_budget():
    provider = reviewer('')
    provider._max_output_tokens = 16384
    result = asyncio.run(review_reply(provider, [Message('user', '你好')], '你好。'))
    assert result.status == 'accepted'
    assert provider.requests[0].max_output_tokens == 16384


def test_review_usage_is_accounted_separately_from_main_anchor(tmp_path):
    main = Provider([[TextDelta('说明。有需要随时找我。'), StreamEnd(input_tokens=20, output_tokens=10, usage_available=True)]])
    review = Provider([[TextDelta('{"suffix":"有需要随时找我。"}'),
                        StreamEnd(input_tokens=40, output_tokens=5, usage_available=True)]])
    _, conv, events = collect(tmp_path, main, review)
    assert sum(event.input_tokens for event in events) == 60
    assert sum(event.output_tokens for event in events) == 15
    assert conv._anchor_input_tokens == 30


def test_transient_review_failure_can_retry_once_without_replaying_task(tmp_path):
    main = Provider([[TextDelta('回答。有需要随时找我。'), StreamEnd()]])
    review = Provider([[TextDelta('partial'), NetworkError('synthetic')],
                       [TextDelta('{"suffix":"有需要随时找我。"}'), StreamEnd()]])
    agent, conv, events = collect(tmp_path, main, review)
    assert len(main.requests) == 1 and len(review.requests) == 2
    assert agent.reply_review_status == 'trimmed'
    assert ''.join(event.text for event in events) == conv.history[-1].content == '回答。'


def test_long_rate_limit_wait_does_not_escape_total_review_deadline():
    provider = Provider([[RateLimitError('synthetic', retry_after=60)]])
    result = asyncio.run(review_reply(provider, [Message('user', '你好')], '你好。'))
    assert len(provider.requests) == 1 and result.status == 'unavailable'


def test_review_retries_are_bounded():
    provider = Provider([[NetworkError('synthetic')], [NetworkError('synthetic')]])
    result = asyncio.run(review_reply(provider, [Message('user', '你好')], '你好。'))
    assert len(provider.requests) == 2 and result.status == 'unavailable'


@pytest.mark.parametrize('draft', [
    '答案是 42。', '总额：18450 元', 'The total is 42.',
    '```python\nprint("有需要随时找我。")\n```',
    '译文：“Let me know if you need anything.”',
    '> 有需要随时找我。', '代码：`有需要随时找我。`',
])
def test_clean_or_protected_answers_skip_model_review(tmp_path, draft):
    main = Provider([[TextDelta(draft), StreamEnd()]])
    review = Provider([])
    agent, conv, events = collect(tmp_path, main, review)
    assert not review.requests and agent.reply_review_status == 'not_needed'
    assert ''.join(event.text for event in events) == conv.history[-1].content == draft


@pytest.mark.parametrize('tail', ['有需要随时找我。', '你想做什么，直接说就行。',
                                 '如果还有其他需要，我可以继续帮你。', 'Feel free to ask me anything.'])
def test_screening_only_requests_review_and_never_deletes(tail):
    draft = '答案是 42。' + tail
    assert needs_review(draft)
    assert review_visible_chars(draft) == len('答案是 42。')


def test_clean_sentences_stream_before_response_finishes(tmp_path):
    review = Provider([])

    class Streaming(Provider):
        async def stream(self, request):
            self.requests.append(request)
            yield TextDelta('答案是 42。')
            await asyncio.sleep(0)
            assert seen == ['答案是 42。']
            yield StreamEnd()

    main = Streaming([])
    seen = []
    agent = Agent(main, new_default_registry(tmp_path), 'policy', reply_review_provider=review)

    async def run():
        async for event in agent.run(Conversation([Message('user', '计算结果')])):
            if event.text:
                seen.append(event.text)

    asyncio.run(run())
    assert not review.requests and agent.reply_review_status == 'not_needed'


@pytest.mark.parametrize('gap', ['，', '。'])
def test_opening_streams_without_punctuation_but_partial_invitation_stays_hidden(tmp_path, gap):
    seen = []
    opening = '推荐先做增量备份'
    expected = opening + ('。' if gap == '。' else '')

    class Live(Provider):
        async def stream(self, request):
            yield TextDelta(opening)
            await asyncio.sleep(0)
            assert seen == [opening]
            yield TextDelta(gap)
            yield TextDelta('有需')
            await asyncio.sleep(0)
            assert ''.join(seen) == expected
            yield TextDelta('要随时找我。')
            yield StreamEnd()

    review = reviewer('有需要随时找我。')
    agent = Agent(Live([]), new_default_registry(tmp_path), 'policy', reply_review_provider=review)
    conv = Conversation([Message('user', '怎么做备份？')])

    async def run():
        async for event in agent.run(conv):
            assert not event.err
            if event.text:
                seen.append(event.text)

    asyncio.run(run())
    assert ''.join(seen) == conv.history[-1].content == expected


@pytest.mark.parametrize('user,body,tail', [
    ('你好', '你好！', '有什么想聊的，或者需要我帮忙的，直接说就行。'),
    ('你好', '你好！', '有什么我可以帮你的吗？'),
    ('您好', '您好', '，有什么可以帮您的？'),
    ('谢谢啦', '不客气', '，有需要随时告诉我。'),
    ('多谢', '别客气', '，有需要再找我。'),
    ('你能做什么？', '可以分析数据、读写文档。', '有具体想做的事，直接说就行。'),
    ('你是谁？可以帮我做什么？', '我是 CodePulse，可以分析数据。', '需要我做什么，直接说就行。'),
    ('你都知道些什么', '通用知识可以直接解释，实时信息需要查证。', '想具体做点什么，直接说就行。'),
])
def test_stock_invitation_needs_no_review_request(tmp_path, user, body, tail):
    main = Provider([[TextDelta(body), TextDelta(tail[:3]), TextDelta(tail[3:]), StreamEnd()]])
    review = Provider([])
    agent, conv, events = collect(tmp_path, main, review, user)
    assert ''.join(event.text for event in events) == conv.history[-1].content == body
    assert not review.requests and agent.reply_review_status == 'trimmed'


@pytest.mark.parametrize('user,body', [
    ('谢谢', '不客气，有需要再找我核对金额。'),
    ('你好', '你好！“有需要随时告诉我。”'),
    ('请原样输出：不客气，有需要再找我。', '不客气，有需要再找我。'),
    ('你是谁？', '我是 CodePulse，能帮你写代码和分析数据。'),
])
def test_social_filter_keeps_substantive_or_requested_text(tmp_path, user, body):
    main = Provider([[TextDelta(body), StreamEnd()]])
    _, conv, events = collect(tmp_path, main, reviewer(''), user)
    assert ''.join(event.text for event in events) == conv.history[-1].content == body


def test_supplemental_social_phrases_do_not_trigger_review_for_a_task(tmp_path):
    draft = '通知正文。有需要再找我。'
    main, review = Provider([[TextDelta(draft), StreamEnd()]]), Provider([])
    _, conv, events = collect(tmp_path, main, review, '写一段通知')
    assert not review.requests
    assert ''.join(event.text for event in events) == conv.history[-1].content == draft


@pytest.mark.parametrize('message', [
    '我不想听建议，直接帮我修复这个问题',
    '用一句话解释原因，然后修复代码',
    '请翻译“我只想倾诉，不想听建议”',
    '我不是只想吐槽',
    '只根据记录，能否判断成功？再写入报告。',
])
def test_focus_leaves_mixed_requests_alone(message):
    from codepulse.prompt.reminder import reply_focus

    assert not reply_focus(message)


def test_translation_followup_is_not_a_greeting(tmp_path):
    from codepulse.prompt import build_system_prompt

    conv = Conversation([Message('user', '接下来每句都翻译成英文'),
                         Message('assistant', '好的。'), Message('user', '你好')])
    main = Provider([[TextDelta('Hello!'), StreamEnd()]])
    agent = Agent(main, new_default_registry(tmp_path), build_system_prompt())

    async def run():
        return [event async for event in agent.run(conv)]

    asyncio.run(run())
    assert '纯寒暄时' not in main.requests[0].reminder
    assert conv.history[-1].content == 'Hello!'


def test_reply_focus_does_not_change_tools_or_take_over_mixed_tasks(tmp_path):
    from codepulse.prompt import build_system_prompt

    def request_for(user):
        main = Provider([[TextDelta('收到。'), StreamEnd()]])
        collect(tmp_path, main, Provider([]), user, system=build_system_prompt())
        return main.requests[0]

    hello = request_for('你好')
    mixed = request_for('你好，帮我核对文件')
    short = request_for('用一句话解释为什么下雨。')
    assert '纯寒暄时' in hello.reminder and '纯寒暄时' not in mixed.reminder
    assert '用户明确限定一句话' in short.reminder
    assert hello.system.stable == mixed.system.stable == short.system.stable
    assert hello.tools == mixed.tools == short.tools
    judgment = request_for('只根据记录，能否确定已经完成？')
    evidence = request_for('只根据执行记录，抽验过就算通过吗？')
    assert '没写结果就说结果未知' in evidence.reminder
    assert evidence.tools == mixed.tools
    work = request_for('只看 src 目录，检查并修复错误。')
    assert '严格限于给定证据' in judgment.reminder
    assert '严格限于给定证据' not in work.reminder
    assert judgment.tools == work.tools == mixed.tools


def test_fragmented_invitation_stays_hidden_until_review(tmp_path):
    main = Provider([[TextDelta('答案是 42。'), TextDelta('有需'), TextDelta('要随时找我。'), StreamEnd()]])
    agent, conv, events = collect(tmp_path, main, reviewer('有需要随时找我。'))
    assert agent.reply_review_status == 'trimmed'
    assert ''.join(event.text for event in events) == conv.history[-1].content == '答案是 42。'


def test_incomplete_clean_sentence_is_not_flushed_before_invitation_arrives():
    prefix = '答案是 42，'
    assert review_visible_chars(prefix) == 0
    assert review_visible_chars(prefix + '有需要随时找我。') == 0


def test_over_limit_draft_streams_fully_and_skips_review(tmp_path):
    draft = '正文' * 6100 + '有需要随时找我。'
    main, review = Provider([[TextDelta(draft), StreamEnd()]]), Provider([])
    agent, conv, events = collect(tmp_path, main, review)
    assert review_visible_chars(draft) == len(draft)
    assert not review.requests and agent.reply_review_status == 'skipped'
    assert ''.join(event.text for event in events) == conv.history[-1].content == draft


def test_review_visible_chars_fast_path_matches_protected_and_unprotected_tails():
    # Plain prose with no protected delimiters takes the fast path cleanly.
    assert review_visible_chars('第一句完成。第二句完成。有需要随时找我。') == len('第一句完成。第二句完成。')
    assert review_visible_chars('进行中的半句') == 0
    # Protected code spans still stream immediately even if they contain risk words.
    assert review_visible_chars('示例：`有需要随时找我`。') == len('示例：`有需要随时找我`。')
    assert review_visible_chars('示例：`有需要随时找我。`后续。') == len('示例：`有需要随时找我。`后续。')
    # Mixed protected split risk still checks masked text accurately (`我是   CodePulse。` triggers review).
    assert review_visible_chars('我是`x`CodePulse。') == 0


@pytest.mark.parametrize('draft', [
    '这样可以缩短耗时，我会建议保持默认设置。',
    '我可以确认全部测试都已通过。',
    'If you set timeout=0, the limit is disabled.',
    'I can confirm that all checks passed.',
    '如果你需要恢复，重启应用即可。',
    '请告诉我需要合并的分支名。',
    '你想查的记录已经过期。',
    'If you need offline access, choose the first plan.',
    '我可以帮你分析报表。',
    '我是 CodePulse，可以协助处理本地文件。',
    'I can help explain the difference between these plans.',
])
def test_benign_technical_phrases_skip_model_review(tmp_path, draft):
    main = Provider([[TextDelta(draft), StreamEnd()]])
    review = Provider([])
    agent, conv, events = collect(tmp_path, main, review)
    assert not review.requests and agent.reply_review_status == 'not_needed'
    assert ''.join(event.text for event in events) == conv.history[-1].content == draft


@pytest.mark.parametrize('user,draft', [
    ('你好', '你好！很高兴见到你。'),
    ('请原样回复', '你好！有什么可以帮你的吗？'),
    ('你叫什么？', '我是 CodePulse。'),
    ('把“有需要直接说”翻译成英文，只给译文', 'Let me know if you need anything.'),
])
def test_short_direct_replies_do_not_need_second_request(tmp_path, user, draft):
    main = Provider([[TextDelta(draft), StreamEnd()]])
    review = Provider([])
    agent, conv, events = collect(tmp_path, main, review, user)
    assert agent.reply_review_status == 'not_needed'
    assert len(main.requests) == 1 and not review.requests
    assert ''.join(ev.text for ev in events) == conv.history[-1].content == draft


@pytest.mark.parametrize('suffix', [
    '如果你需要发布，必须先验证备份。', '还没有完成验证。有需要随时找我。',
    '如果你需要恢复，请先停止服务。', '有需要随时找我。还有两个用例失败。',
    '我可以帮你恢复，但必须先备份。', '有需要随时找我。目前只检查了源码。',
])
def test_review_cannot_remove_substantive_limits_or_steps(tmp_path, suffix):
    draft = '已保存。' + suffix
    main = Provider([[TextDelta(draft), StreamEnd()]])
    agent, conv, events = collect(tmp_path, main, reviewer(suffix), '现在可以发布了吗？')
    assert ''.join(ev.text for ev in events) == conv.history[-1].content == draft


@pytest.mark.parametrize('draft', [
    '第一句。第二句。第三句。有需要随时找我。',
    '你看完了。需要我帮忙吗？如果还有需要，我可以继续帮你。',
    '回复。' * 160 + '示例：`有需要随时找我。`。有效结论。直接说就行。',
    '我已经校验。\n> 有需要直接说。\n\n已完成。\nFeel free to ask.',
    '说明。\n```text\n我是 CodePulse。有需要随时找我。\n```\n已完成。可以继续帮你。',
])
def test_visible_boundary_matches_sentence_by_sentence_reference(draft):
    from codepulse.agent import reply_review as review

    for length in range(1, len(draft) + 1):
        partial = draft[:length]
        start = max(0, length - TAIL_CHARS)
        masked = review._unprotected_text(partial)
        for boundary in review.SENTENCE_END.finditer(partial, start):
            if review.TAIL_RISK.search(masked[start:boundary.end()]):
                break
            start = boundary.end()
        assert review_visible_chars(partial) == start


def test_split_opening_fence_does_not_hide_the_following_invitation(monkeypatch):
    from codepulse.agent import reply_review as review

    monkeypatch.setattr(review, '_SCAN_CACHE', None)
    first = '示例：`欢迎`。\n``'
    assert review_visible_chars(first) == len(first) - 2
    body = first + '`text\n内容\n```\n'
    assert review_visible_chars(body + '有需要随时找我。') == len(body)


@pytest.mark.parametrize('ending', [
    '欢迎页可以查看所有后台任务。', '随时可以恢复到旧版。', '欢迎来信。',
    '有需要随时找我，但发布前要备份。', '本机文件已经保存。有需要随时找我。',
    '我可以帮你分析报表。', 'I can help explain the difference between the two plans.',
])
def test_review_never_drops_a_meaningful_clause(ending):
    draft = '结果。' + ending
    assert apply_suffix(draft, ending, '说明情况') == draft


@pytest.mark.parametrize('gap', ['\n', '\n\n', '\r\n'])
def test_trim_preserves_already_streamed_paragraph_gap(tmp_path, gap):
    body = '查询完成。' + gap
    tail = '有需要随时找我。'
    agent, conv, events = collect(tmp_path, Provider([[TextDelta(body), TextDelta(tail), StreamEnd()]]),
                                  reviewer(tail), '查询结果呢？')
    assert agent.reply_review_status == 'trimmed'
    assert ''.join(ev.text for ev in events) == conv.history[-1].content == body


def test_unset_review_budget_does_not_fail_the_main_answer(tmp_path):
    review = reviewer('有需要随时找我。')
    review._max_output_tokens = None
    main = Provider([[TextDelta('回答。有需要随时找我。'), StreamEnd()]])
    _, conv, events = collect(tmp_path, main, review)
    assert not any(e.err for e in events)
    assert review.requests[0].max_output_tokens == 1024
    assert conv.history[-1].content == '回答。'


def test_review_does_not_delete_literal_with_different_outer_punctuation(tmp_path):
    draft = '通知。有需要随时找我。'
    main = Provider([[TextDelta(draft), StreamEnd()]])
    review = reviewer('有需要随时找我。')
    _, conv, events = collect(tmp_path, main, review, '末句必须包含“有需要随时找我”')
    assert not review.requests
    assert ''.join(e.text for e in events) == conv.history[-1].content == draft


def test_required_literal_outside_review_context_survives(tmp_path):
    from unittest.mock import Mock

    from codepulse.agent.types import _Response
    from codepulse.llm import Request

    draft = '通知。有需要随时找我。'
    review = reviewer('有需要随时找我。')
    agent = Agent(Provider([]), new_default_registry(tmp_path), 'policy', reply_review_provider=review)
    agent._task_goal = '正文必须包含“有需要随时找我”'
    agent._task_updates = []
    agent._trace = Mock()
    active = _Response(text=draft, end=StreamEnd(), visible_chars=3)
    request = Request(messages=[Message('user', '请按原有要求交付。')])

    async def run():
        return [e async for e in agent._run_reply_review(request, active, 1)]

    events = asyncio.run(run())
    assert len(review.requests) == 1 and agent.reply_review_status == 'accepted'
    assert active.text == draft and draft[:3] + ''.join(e.text for e in events) == draft


def test_review_failure_is_internal_even_when_retried(tmp_path):
    main = Provider([[TextDelta('已确认。有需要随时找我。'), StreamEnd()]])
    review = Provider([[NetworkError('offline')], [TextDelta('{"suffix":""}'), StreamEnd()]])
    records = []
    from codepulse.request_trace import TurnTrace
    from unittest.mock import patch
    with patch.object(TurnTrace, 'begin', lambda *args: lambda event, **fields: records.append((event, fields))):
        collect(tmp_path, main, review)
    errors = [fields for event, fields in records if event == 'request_error']
    assert len(errors) == 1 and errors[0]['purpose'] == 'reply_review'


@pytest.mark.parametrize('verify', [True, False])
def test_review_preserves_real_tool_effects_and_verification_status(tmp_path, verify):
    from test_backend_chain import agent_for

    write = ToolCallComplete('save', 'write', {'path': 'result.txt', 'content': '42'})
    check = ToolCallComplete('check', 'verify_task', {'checks': [
        {'kind': 'file_contains', 'path': 'result.txt', 'contains': '42'}]})
    scripts = [[write, StreamEnd(stop_reason='tool_calls')]]
    if verify:
        scripts.append([check, StreamEnd(stop_reason='tool_calls')])
    scripts.append([TextDelta('已写入。有需要随时找我。'), StreamEnd()])
    main, review = Provider(scripts), reviewer('有需要随时找我。')
    agent = agent_for(tmp_path, main, reply_review_provider=review)
    conversation = Conversation([Message('user', '将结果保存到 result.txt 并验证内容')])

    async def run():
        return [event async for event in agent.run(conversation)]

    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert (tmp_path/'result.txt').read_text() == '42'
    assert len(main.requests) == (3 if verify else 2) and len(review.requests) == 1
    assert agent.completion_report['status'] == ('completed' if verify else 'partial')
    notices = [event.notice for event in events if event.notice_kind == 'verification']
    assert any('尚未验收' in notice for notice in notices) == (not verify)
    assert conversation.history[-1].content == '已写入。'


def test_waiting_for_user_does_not_schedule_style_review(tmp_path):
    draft = '你希望我继续哪项？\n1. 文件整理\n2. 数据统计'
    main, review = Provider([[TextDelta(draft), StreamEnd()]]), Provider([])
    _, conv, events = collect(tmp_path, main, review, '选一项再做')
    assert not review.requests and events[-1].stop_reason == 'needs_input'
    assert conv.history[-1].turn_status == 'needs_input' and conv.history[-1].content == draft


def test_explicit_translation_is_visible_immediately_even_after_tool_result(tmp_path):
    first = 'Let me know'
    seen = []

    class Live(Provider):
        async def stream(self, request):
            if not self.requests:
                self.requests.append(request)
                yield ToolCallComplete('read1', 'read', {'path': 'source.txt'})
                yield StreamEnd(stop_reason='tool_calls')
                return
            yield TextDelta(first)
            await asyncio.sleep(0)
            assert seen == [first]
            yield TextDelta(' if you need anything.')
            yield StreamEnd()

    (tmp_path/'source.txt').write_text('有需要随时找我。', encoding='utf-8')
    review = Provider([])
    agent = Agent(Live([]), new_default_registry(tmp_path), 'policy', reply_review_provider=review)
    conv = Conversation([Message('user', '读取 source.txt 翻成英文，仅输出译文')])

    async def run():
        async for event in agent.run(conv):
            assert not event.err
            if event.text:
                seen.append(event.text)

    asyncio.run(run())
    assert not review.requests
    assert ''.join(seen) == conv.history[-1].content == 'Let me know if you need anything.'


@pytest.mark.parametrize('opening', [
    '我来帮你先检查这几个测试空间，确认范围后再删除。',
    '\n我来帮你检查这几个测试空间目录。',
    '我先看下这几个测试空间目录，确认影响后再清理',
])
def test_opening_text_flushes_strictly_before_first_tool_call_when_review_active(tmp_path, opening):
    """Buffered pre-tool prose (including TAIL_RISK phrases or leading newline) must emit before ToolCallStart."""
    from codepulse.llm import ToolCallStart

    (tmp_path / 'sample.txt').write_text('ok', encoding='utf-8')
    main = Provider([
        [
            TextDelta(opening),
            ToolCallStart('r1', 'read'),
            ToolCallComplete('r1', 'read', {'path': 'sample.txt'}),
            StreamEnd(stop_reason='tool_calls'),
        ],
        [
            TextDelta('检查完毕。'),
            StreamEnd(),
        ],
    ])
    review = Provider([])
    _, conv, events = collect(tmp_path, main, review, '帮我检查一下 sample.txt')

    first_tool_idx = next(i for i, ev in enumerate(events) if ev.tool is not None)
    before_tool_text = ''.join(ev.text for ev in events[:first_tool_idx] if ev.text)
    assert before_tool_text == opening
    assert any(ev.text_done for ev in events[:first_tool_idx])
    assert not review.requests
    assert conv.history[-1].content == '检查完毕。'


def test_silent_tool_round_does_not_emit_spurious_text_done_after_tool_start(tmp_path):
    """When a tool round emits no prose at all, review_tail must not emit text_done after ToolCallStart."""
    from codepulse.llm import ToolCallStart

    (tmp_path / 'sample.txt').write_text('ok', encoding='utf-8')
    main = Provider([
        [
            ToolCallStart('r1', 'read'),
            ToolCallComplete('r1', 'read', {'path': 'sample.txt'}),
            StreamEnd(stop_reason='tool_calls'),
        ],
        [
            TextDelta('完成。'),
            StreamEnd(),
        ],
    ])
    _, _, events = collect(tmp_path, main, Provider([]), '读 sample.txt')
    first_tool_idx = next(i for i, ev in enumerate(events) if ev.tool is not None)
    second_iter_idx = next(i for i, ev in enumerate(events) if ev.iteration == 2)
    assert not any(ev.text_done for ev in events[first_tool_idx:second_iter_idx])

