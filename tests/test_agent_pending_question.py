"""正文里的选择式追问：只有"问题句 + 编号候选"收尾才算停在等回答。

判定偏保守：漏判的代价是回到旧行为（收尾成已完成），误判的代价是给用户弹一张
他并没有被问到的卡片，所以每个反例都得留在用例里。
"""
import pytest

from codepulse.agent.pending_question import pending_choice


def test_question_followed_by_numbered_options_is_pending():
    question = pending_choice('先确认你想要的方向，再动手：\n\n'
                              'v7 的声音具体哪里不对？\n\n'
                              '1. 台词内容不对：说的不是那三句（推荐先确认）\n'
                              '2. 内容和语速基本对，但声音太小/含糊听不清\n'
                              '3. 声音听着不像画里的人，像外面配的旁白')
    assert question is not None
    assert question.question == 'v7 的声音具体哪里不对？'
    assert question.reason == '先确认你想要的方向，再动手'
    assert [option['label'] for option in question.options] == [
        '台词内容不对：说的不是那三句（推荐先确认）',
        '内容和语速基本对，但声音太小/含糊听不清',
        '声音听着不像画里的人，像外面配的旁白',
    ]


@pytest.mark.parametrize('separator,numbers', [('、', ('1', '2')), (')', ('1', '2')),
                                                ('.', ('1', '2', '3'))])
def test_separators_and_counts(separator, numbers):
    lines = [f'{number}{separator} 做法{number}' for number in numbers]
    question = pending_choice('你要先做哪一步？\n' + '\n'.join(lines))
    assert question is not None
    assert len(question.options) == len(numbers)


def test_bold_numbering_is_recognised():
    question = pending_choice('要继续吗？\n\n**1.** 现在继续\n**2.** 明天再说')
    assert question is not None and question.question == '要继续吗？'
    assert [option['label'] for option in question.options] == ['现在继续', '明天再说']


@pytest.mark.parametrize('text', [
    # 邀约句没有候选：正常收尾。
    '改好了，两遍都通过。要我继续跑全量测试吗？',
    # 问号只是正文内容。
    '问号表示疑问，例如“好吗？”',
    # 编号是步骤，不是候选。
    '按这三步做：\n1. 打开配置\n2. 改 samplerate\n3. 重启服务',
    # 编号是解释的原因，不是给用户的选择。
    '声音听起来为什么不对？\n\n1. 采样率不一致\n2. 混响过重',
    # 列表在中间，回复还在继续。
    '处理方案如下：\n1. 先重采样\n2. 再降噪\n\n两步可以一次做完。',
    # 围栏里的编号是示例。
    '示例：\n```\n1. a\n2. b\n```\n都写好了。',
    # 编号断号：这是清单，不是选择题。
    '要改哪几处？\n1. 台词\n2. 音量\n\n3. 音色',
    # 太多条目已经是一份清单。
    '要改哪几处？\n1. a\n2. b\n3. c\n4. d\n5. e\n6. f',
    # 列表后面还有话，说明没停在等回答。
    'v7 的声音具体哪里不对？\n1. 台词\n2. 音量\n\n先说一下，我好动手。',
])
def test_ordinary_replies_are_not_turned_into_a_card(text):
    assert pending_choice(text) is None


def test_empty_input_is_not_a_question():
    assert pending_choice('') is None
    assert pending_choice(None) is None
