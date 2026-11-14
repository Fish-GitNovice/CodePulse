"""A non-blocking, structured request for genuinely missing user information."""
from __future__ import annotations

import json

from .base import Result


class AskUser:
    name = 'ask_user'
    description = ('仅当缺失信息阻止下一步且无法从用户原文、上下文或可用只读查询中确定时使用。'
                   '需要说明缺失项及原因；不要因同音、相近拼写或名称相似而制造歧义。'
                   '选项 value 使用对象的准确原名，label 可补充行政区/路径等信息；'
                   '真正同名对象允许相同 value。优先提供3个清晰选项（不足3个真实候选时不要凑数），界面另提供自由说明。'
                   '用户已给出的语言、项目形式和偏好不再重复询问；常规可逆实现自行决定并继续。'
                   '下一步必须由用户本人完成时同样用它交接：登录、验证码/短信或二次验证、系统授权弹窗、'
                   '需要人工核对网页或设备状态；把选项写成「我已完成，继续」这类完成信号，'
                   '把回合停在等待态，用户提交后再接着做原任务——不要用一段正文请用户操作后就结束回合，'
                   '那会让任务断在半路。密码、验证码等凭据由用户自己在浏览器或系统窗口输入，'
                   '不以任何形式索取，也不写进对话。'
                   '调用后等待用户提交选择，再继续原任务；不能用于绕过操作审批。')
    parameters = {
        'type': 'object', 'additionalProperties': False,
        'properties': {
            'question': {'type': 'string', 'description': '给用户的简短问题'},
            'missing_information': {'type': 'string', 'description': '具体缺少哪个必要信息'},
            'reason': {'type': 'string', 'description': '为何会影响下一步，已有上下文/查询为何无法确定'},
            'options': {'type': 'array', 'maxItems': 3, 'description': '优先提供3个清晰、可区分的选项；仅有2个真实候选时提供2个，无合理选项时省略。自由说明由界面提供，不占选项。', 'items': {
                'type': 'object', 'additionalProperties': False,
                'properties': {'label': {'type': 'string'}, 'value': {'type': 'string'}},
                'required': ['label', 'value']}},
        }, 'required': ['question', 'missing_information', 'reason'],
    }
    read_only = True
    requires_permission = False
    is_system = True

    async def execute(self, args):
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
        agent.pending_clarification = clarification
        return Result(json.dumps({'status': 'needs_input', 'missing_information': clarification.missing_information},
                                 ensure_ascii=False), False, 'needs_input')
