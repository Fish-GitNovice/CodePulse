"""Update the active session's plan without modifying task files."""
import json
from typing import Any

from .base import Result


class UpdatePlan:
    name = 'update_plan'
    description = ('创建或更新当前会话的结构化计划；复杂、多步骤任务使用，简单问答不需要。'
                   '步骤须可验证，最多一个 in_progress。完成步骤后及时更新状态；'
                   '改变步骤标题或顺序时必须在 explanation 说明原因。状态是进度声明，不能代替实际验收。'
                   '仅写入会话计划元数据，不修改任务文件；规划模式也可使用。')
    parameters = {
        'type': 'object', 'additionalProperties': False,
        'properties': {
            'steps': {'type': 'array', 'minItems': 1, 'maxItems': 12, 'items': {
                'type': 'object', 'additionalProperties': False,
                'properties': {'title': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                               'status': {'type': 'string', 'enum': ['pending', 'in_progress', 'completed']}},
                'required': ['title', 'status']}},
            'explanation': {'type': 'string', 'maxLength': 1000},
        }, 'required': ['steps'],
    }
    # Read-only with respect to user work; internal plan metadata is the sole write.
    read_only = True
    requires_permission = False
    is_system = True

    async def execute(self, args: str | dict[str, Any]) -> Result:
        from ..agent.context import current_caller
        from ..agent.plan import PlanDoc
        caller = current_caller()
        if caller is None:
            return Result('计划工具必须从 Agent 回合调用。', True, 'missing_context')
        agent, _ = caller
        store = getattr(agent, 'plan_store', None)
        if store is None:
            return Result('当前会话没有可用计划存储。', True, 'plan_unavailable')
        try:
            if isinstance(args, str):
                args = json.loads(args)
            if not isinstance(args, dict):
                raise ValueError('计划参数必须为对象。')
            previous = store.load()
            doc = PlanDoc.parse({**args, 'revision': previous.revision + 1 if previous else 1})
            if previous and tuple(s.title for s in previous.steps) != tuple(s.title for s in doc.steps) and not doc.explanation:
                return Result('改变计划步骤或顺序时，须用 explanation 说明改动原因。', True, 'plan_explanation_required')
            store.save(doc)
        except (ValueError, TypeError, OSError, UnicodeError) as exc:
            return Result(f'计划未更新：{exc}', True, 'plan_save_error')
        agent.plan = doc
        return Result(json.dumps(doc.payload(), ensure_ascii=False))
