"""A non-blocking, structured request for genuinely missing user information."""
from __future__ import annotations

import json
import re

from collections.abc import Sequence
from typing import Any

from ..llm import Message
from .base import Result


# 同一条任务链里最多连续追问几次。追问会打断用户，第三次开始一律要求模型
# 按现有信息自行决定——这是提示词之外的硬兜底，模型读不懂提示词时也拦得住。
MAX_QUESTION_CHAIN = 2
_CHAIN_SCAN_LIMIT = 60
_HUMAN_HANDOFF_RE = re.compile(
    r'(?:请|需要|先|前往|在浏览器|到浏览器|去|自行).{0,18}'
    r'(?:登录|登陆|完成.{0,6}验证|输入.{0,6}验证码|二次验证|2fa|mfa|passkey|系统授权|人工核对)'
    r'|(?:please|complete|finish|need(?:s)?\s+you\s+to).{0,22}'
    r'(?:log\s*in|sign\s*in|captcha|2fa|mfa|passkey|authoriz)',
    re.I,
)
_DESTRUCTIVE_ACTION_RE = re.compile(
    r'永久删除|移入回收站|回收站|删除|清理|清空|清库|删库|彻底移除|覆盖(?:定稿|原文件|已有)?|'
    r'丢弃(?:未提交|修改|变更)|改写历史|强制推送|不可逆|'
    r'\b(?:delete|remove|purge|truncate|drop\s+table|overwrite|force\s+push|irreversible|recycle\s+bin|trash)\b',
    re.I,
)
_CONFIRM_DECISION_RE = re.compile(
    r'确认|二次确认|风险|保留|永久|回收站|直接删|是否继续|处理方式|清理方式|删除方式|'
    r'\b(?:confirm|confirmation|proceed|permanent|trash|recycle|keep)\b',
    re.I,
)


def _normalized(text: object) -> str:
    return ' '.join(str(text).split()).casefold()


def _chain_ask_calls(history: Sequence[Message]) -> list[dict[str, Any]]:
    """返回当前任务链内所有有效（未出错）的 ask_user 调用入参列表。"""
    scan = history[-_CHAIN_SCAN_LIMIT:]
    errored_ids = {
        result.tool_use_id
        for message in scan
        for result in message.tool_results
        if result.is_error and result.tool_use_id
    }
    calls: list[dict[str, Any]] = []
    for message in reversed(history[-_CHAIN_SCAN_LIMIT:-1]):
        if message.role != 'assistant':
            continue
        if message.turn_status not in ('', 'needs_input'):
            break
        for call in message.tool_uses:
            if call.name == 'ask_user' and isinstance(call.input, dict):
                if call.tool_use_id and call.tool_use_id in errored_ids:
                    continue
                calls.append(call.input)
    return calls


def asked_in_chain(history: Sequence[Message]) -> list[str]:
    """当前任务里已经问过的问题（同一件事不该问第二遍）。

    任务链靠 `turn_status` 划界：一路往回收，遇到已收尾的回合就停。要注意
    两件事——`ask_user` 的调用挂在**工具轮**那条 assistant 消息上（`turn_status`
    是空的），问题文本单独存进紧随其后的 `needs_input` 消息；本次调用自己的
    那条消息在这之前已经写入 `history[-1]`，不能算进"已经问过"。
    因参数校验失败、权限拒绝等原因未真正呈递给用户的出错调用也不计入已提问。
    """
    asked: list[str] = []
    for payload in _chain_ask_calls(history):
        items = payload.get('questions')
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    asked.append(_normalized(item.get('question', '')))
        else:
            asked.append(_normalized(payload.get('question', '')))
    return asked


def asked_rounds_in_chain(history: Sequence[Message]) -> int:
    """当前任务链里实际发起过的追问轮数（一次多题 batch 计为 1 轮）。"""
    return len(_chain_ask_calls(history))


_QUESTION_ITEM_PROPERTIES = {
    'question': {'type': 'string', 'description': '一句话问题（≤40字），只写需用户决定的内容；背景放 reason。'},
    'missing_information': {'type': 'string', 'description': '缺少的必要信息'},
    'reason': {'type': 'string', 'description': '为何影响下一步且无法推断'},
    'options': {'type': 'array', 'maxItems': 3, 'description': '2–3 个真实选项，首项标推荐；无合理候选可省略（界面自带自由输入）。', 'items': {
        'type': 'object', 'additionalProperties': False,
        'properties': {'label': {'type': 'string'}, 'value': {'type': 'string'}},
        'required': ['label', 'value']}},
}

_COMPACT_ITEM_PROPERTIES = {
    'question': {'type': 'string', 'description': '同顶层 question'},
    'missing_information': {'type': 'string', 'description': '同顶层 missing_information'},
    'reason': {'type': 'string', 'description': '同顶层 reason'},
    'options': {'type': 'array', 'maxItems': 3, 'items': {
        'type': 'object', 'additionalProperties': False,
        'properties': {'label': {'type': 'string'}, 'value': {'type': 'string'}},
        'required': ['label', 'value']}},
}


class AskUser:
    name = 'ask_user'
    description = (
        "仅当上下文无法推断、猜错代价高且无合理默认，或执行删除/清库等高危不可逆操作前需要用户二次确认时调用；"
        "可查证的配置/路径/依赖先用工具查，已给信息不再问，连续追问≤2次。"
        "需先展示待删清单或影响说明时，可在同条回复正文列出清单再调用本工具（勿仅在正文里写“请回复确认”就结束回合）。"
        "2–4 个独立问题用 questions 一次提交；优先给 2–3 个真实选项（首项标推荐，value 用原名）。"
        "需用户登录、验证码、2FA、系统授权或人工核对时也用此工具交接进入等待态（勿索取凭据或用于绕过操作审批）。"
    )
    parameters = {
        'type': 'object', 'additionalProperties': False,
        'properties': {
            **_QUESTION_ITEM_PROPERTIES,
            'questions': {
                'type': 'array',
                'minItems': 2,
                'maxItems': 4,
                'description': '一次提交 2–4 个独立问题（与单题字段二选一）。',
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'properties': _COMPACT_ITEM_PROPERTIES,
                    'required': ['question', 'missing_information', 'reason'],
                },
            },
        },
    }
    read_only = True
    serial = True
    requires_permission = False
    is_system = True

    async def execute(self, args: str | dict[str, Any]) -> Result:
        from ..runtime_context import current_caller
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
        is_human_handoff = any(
            _HUMAN_HANDOFF_RE.search(item.question + ' ' + item.missing_information + ' ' + item.reason)
            for item in clarification.items
        )
        is_destructive_confirm = any(
            _DESTRUCTIVE_ACTION_RE.search(blob) and _CONFIRM_DECISION_RE.search(blob)
            for item in clarification.items
            for blob in (
                item.question + ' ' + item.missing_information + ' ' + item.reason + ' '
                + ' '.join(o.get('label', '') for o in item.options),
            )
        )
        rounds = asked_rounds_in_chain(conversation.history)
        if rounds >= MAX_QUESTION_CHAIN and not is_human_handoff and not is_destructive_confirm:
            return Result(json.dumps({'status': 'clarification_budget',
                                      'message': f'本任务已经连续追问 {rounds} 次；剩下的不确定项'
                                                 '按现有信息选合理默认值继续执行，并在回复里一句话说明假设，'
                                                 '不要再追问。'},
                                     ensure_ascii=False), True, 'clarification_budget')
        if getattr(agent, "pending_clarification", None) is not None:
            return Result("已在等待用户回答，保留上一条追问。", True, "clarification_pending")
        agent.pending_clarification = clarification
        summary_missing = '；'.join(item.missing_information for item in clarification.items)
        return Result(json.dumps({'status': 'needs_input', 'missing_information': summary_missing},
                                 ensure_ascii=False), False, 'needs_input')
