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


def test_tool_rounds_keep_stable_policy_and_refresh_reminder_periodically(tmp_path):
    from codepulse.prompt import build_system_prompt
    (tmp_path/'a.txt').write_text('synthetic', encoding='utf-8')
    main = Provider([
        [TextDelta('读取资料。'), ToolCallComplete('r1', 'read', {'path': 'a.txt'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('文件内容为 synthetic。直接说你还想做什么。'), StreamEnd()],
    ])
    review = reviewer('直接说你还想做什么。')
    _, conv, events = collect(tmp_path, main, review, '读取 a.txt', system=build_system_prompt())
    assert len(main.requests) == 2 and len(review.requests) == 1
    assert '【当前回复要求】' in main.requests[0].reminder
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
])
def test_benign_technical_phrases_skip_model_review(tmp_path, draft):
    main = Provider([[TextDelta(draft), StreamEnd()]])
    review = Provider([])
    agent, conv, events = collect(tmp_path, main, review)
    assert not review.requests and agent.reply_review_status == 'not_needed'
    assert ''.join(event.text for event in events) == conv.history[-1].content == draft
