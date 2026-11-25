"""A non-blocking, structured request for genuinely missing user information."""
from __future__ import annotations

import json

from collections.abc import Sequence
from typing import Any

from ..llm import Message
from .base import Result


# 同一条任务链里最多连续追问几次。追问会打断用户，第三次开始一律要求模型
# 按现有信息自行决定——这是提示词之外的硬兜底，模型读不懂提示词时也拦得住。
MAX_QUESTION_CHAIN = 2
_CHAIN_SCAN_LIMIT = 60


def _normalized(text: object) -> str:
    return ' '.join(str(text).split()).casefold()


def asked_in_chain(history: Sequence[Message]) -> list[str]:
    """当前任务里已经问过的问题（同一件事不该问第二遍）。

    任务链靠 `turn_status` 划界：一路往回收，遇到已收尾的回合就停。要注意
    两件事——`ask_user` 的调用挂在**工具轮**那条 assistant 消息上（`turn_status`
    是空的），问题文本单独存进紧随其后的 `needs_input` 消息；本次调用自己的
    那条消息在这之前已经写入 `history[-1]`，不能算进"已经问过"。
    """
    asked = []
    for message in reversed(history[-_CHAIN_SCAN_LIMIT:-1]):
        if message.role != 'assistant':
            continue
        if message.turn_status not in ('', 'needs_input'):
            break
        for call in message.tool_uses:
            if call.name == 'ask_user' and isinstance(call.input, dict):
                items = call.input.get('questions')
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict):
                            asked.append(_normalized(item.get('question', '')))
                else:
                    asked.append(_normalized(call.input.get('question', '')))
    return asked


_QUESTION_ITEM_PROPERTIES = {
    'question': {'type': 'string', 'description':
                 '给用户的一句话问题，尽量不超过 40 字，只写需要用户决定的那一句；'
                 '背景、解释和"为什么问你"放 reason（界面折叠在提示里），不要写进 question。'},
    'missing_information': {'type': 'string', 'description': '具体缺少哪个必要信息'},
    'reason': {'type': 'string', 'description': '为何会影响下一步，已有上下文/查询为何无法确定'},
    'options': {'type': 'array', 'maxItems': 3, 'description': '优先提供3个清晰、可区分的选项；仅有2个真实候选时提供2个，无合理选项时省略。自由说明由界面提供，不占选项。', 'items': {
        'type': 'object', 'additionalProperties': False,
        'properties': {'label': {'type': 'string'}, 'value': {'type': 'string'}},
        'required': ['label', 'value']}},
}


class AskUser:
    name = 'ask_user'
    description = ('追问会打断用户，是最后手段，不是默认流程。只有三条同时成立才允许调用：'
                   '①上下文推不出来；②猜错的代价大到不值得赌（大量返工、花钱、不可恢复、对外发出）；'
                   '③不存在能一句话说明的合理默认。任何一条不成立就自己决定、做完说明假设，不要调用。'
                   '偏好类选择（尺寸、帧率、风格、命名、目录组织）永远自己定；'
                   '本机配置值、设置项、依赖、路径、版本、运行结果都用工具去查，不要问用户。'
                   '技术选型、命名、目录结构等可逆选择自行决定，并在回复里一句话说明假设。'
                   '同一个问题在一个任务里只问一次；连续追问不超过两次，之后的项按现有信息决定。'
                   '若确实需要同时确认 2–4 个独立决策，请通过 questions 数组在一次调用中一并提出，'
                   '界面会提供前后切换按钮让用户逐题作答并统一提交，不要分多次轮流打断用户。'
                   '程序已经给出唯一修复路径的（信任门、缺配置、设置项保存、装依赖），把那条路径写清即可，'
                   '不要做成选择题。'
                   '需要说明缺失项及原因；不要因同音、相近拼写或名称相似而制造歧义。'
                   '选项 value 使用对象的准确原名，label 可补充行政区/路径等信息；'
                   '真正同名对象允许相同 value。第一个选项写你推荐的默认值并在 label 标「推荐」；'
                   '优先提供3个清晰选项（不足3个真实候选时不要凑数），界面另提供自由说明。'
                   '用户已给出的语言、项目形式和偏好不再重复询问。'
                   '下一步必须由用户本人完成时同样用它交接：登录、验证码/短信或二次验证、系统授权弹窗、'
                   '需要人工核对网页或设备状态；把选项写成「我已完成，继续」这类完成信号，'
                   '把回合停在等待态，用户提交后再接着做原任务——不要用一段正文请用户操作后就结束回合，'
                   '那会让任务断在半路。密码、验证码等凭据由用户自己在浏览器或系统窗口输入，'
                   '不以任何形式索取，也不写进对话。'
                   '调用后等待用户提交选择，再继续原任务；不能用于绕过操作审批。')
    parameters = {
        'type': 'object', 'additionalProperties': False,
        'properties': {
            **_QUESTION_ITEM_PROPERTIES,
            'questions': {
                'type': 'array',
                'minItems': 2,
                'maxItems': 4,
                'description': '一次提出多个互不依赖的问题（2–4 个）时使用此字段；与单题字段二选一，不要混用。',
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'properties': _QUESTION_ITEM_PROPERTIES,
                    'required': ['question', 'missing_information', 'reason'],
                },
            },
        },
    }
    read_only = True
    requires_permission = False
    is_system = True

    async def execute(self, args: str | dict[str, Any]) -> Result:
        from ..agent.context import current_caller
        from ..agent.decision import Clarification
        try:
            if isinstance(args, str):
                args = json.loads(args)
            clarification = Clarification.parse(args)
        except (ValueError, TypeError) as exc:
            return Result(str(exc), True, 'invalid_arguments')
        caller = current_caller()
        if caller is None:
            return Result('追问工具必须从 Agent 回合调用', True, 'missing_context')
        agent, conversation = caller
        if agent.is_subagent:
            return Result('协作成员应把缺失信息报告给主 Agent，不能直接打断用户', True, 'subagent_clarification')
        provided = clarification.redundant_value(agent._last_user_text(conversation))
        if provided is not None:
            # This is evidence of a mention, not an automatic consent/selection.
            return Result(json.dumps({'status': 'information_present', 'mentioned_value': provided,
                                      'message': '用户原文已经提及此准确名称；结合否定、比较等语义重新检查，不要以同音或相近名称要求重复确认。'},
                                     ensure_ascii=False), True, 'redundant_clarification')
        # 追问是打断：同一任务里问过的不再问第二遍，整条链也不超过 MAX_QUESTION_CHAIN 次。
        # 提示词已经要求模型自己判断，这里是模型没照做时的硬拦截。
        asked = asked_in_chain(conversation.history)
        if any(_normalized(item.question) in asked for item in clarification.items):
            return Result(json.dumps({'status': 'already_asked',
                                      'message': '这个问题在本任务里已经问过一次；按用户上次的选择继续，'
                                                 '不要再问同一件事。'},
                                     ensure_ascii=False), True, 'repeated_clarification')
        if len(asked) >= MAX_QUESTION_CHAIN:
            return Result(json.dumps({'status': 'clarification_budget',
                                      'message': f'本任务已经连续追问 {len(asked)} 次；剩下的不确定项'
                                                 '按现有信息选合理默认值继续执行，并在回复里一句话说明假设，'
                                                 '不要再追问。'},
                                     ensure_ascii=False), True, 'clarification_budget')
        agent.pending_clarification = clarification
        summary_missing = '；'.join(item.missing_information for item in clarification.items)
        return Result(json.dumps({'status': 'needs_input', 'missing_information': summary_missing},
                                 ensure_ascii=False), False, 'needs_input')
