"""Fork 路径的消息构造与识别。

Fork 式与定义式最根本的区别是**对话历史**：定义式从空白开始，Fork 式克隆父
Agent 的完整对话。这样有两个好处——子 Agent 知道你们之前在聊什么，不需要把
背景再说一遍；请求前缀与父对话完全一致，prompt cache 几乎全额命中。

克隆历史有两个坑必须处理：
1. 父对话最后一条 assistant 消息里的 tool_use 可能还没有对应结果（父 Agent 刚
   发起调用就被 fork 了）。消息格式要求 tool_use 必须有配对的 tool_result，
   所以要补 placeholder，否则子 Agent 的第一次请求会被协议层拒绝。
2. 子 Agent 继承了父的系统提示，那段提示里写着「你可以创建子 Agent」「必要时
   和用户确认」。Fork Boilerplate 的作用就是覆盖这些默认行为，把它从交互式
   助手切换成执行型工人。
"""

from __future__ import annotations

from copy import deepcopy

from ..llm import Message, ToolResultBlock

FORK_BOILERPLATE_TAG = "<fork_boilerplate>"

FORK_BOILERPLATE = """<fork_boilerplate>
你是一个 Fork 出来的工作进程。你不是主 Agent。
规则（不可协商）：
1. 不能再 Fork（调用 Agent 工具会被拦截）。
2. 不要对话、不要提问、不要请求确认。
3. 直接使用工具：读文件、搜索代码、做修改。
4. 严格限制在你被分配的任务范围内。
5. 最终报告以 "Scope:" 开头，500 字以内。
</fork_boilerplate>

"""

PLACEHOLDER_RESULT = "[forked, skipped]"


def build_forked_messages(parent_msgs: list[Message], task: str) -> list[Message]:
    """克隆父对话 → 补齐悬空 tool_use → 追加 Boilerplate + 任务。"""
    cloned = deepcopy(list(parent_msgs))
    result_ids = {result.tool_use_id for message in cloned for result in message.tool_results}
    dangling: list[str] = []
    for message in cloned:
        for call in message.tool_uses:
            if call.tool_use_id not in result_ids and call.tool_use_id not in dangling:
                dangling.append(call.tool_use_id)
    if dangling:
        cloned.append(
            Message(
                role="user",
                content="",
                tool_results=[ToolResultBlock(tool_use_id, PLACEHOLDER_RESULT, True) for tool_use_id in dangling],
            )
        )
    cloned.append(Message(role="user", content=FORK_BOILERPLATE + task))
    return cloned


def is_fork_context(messages: list[Message]) -> bool:
    """历史里是否含 Fork Boilerplate 标记。

    调用方身份丢失时（例如对话压缩把上下文标记弄丢了）靠这个兜底判断嵌套。
    """
    return any(FORK_BOILERPLATE_TAG in (message.content or "") for message in messages)


__all__ = [
    "FORK_BOILERPLATE",
    "FORK_BOILERPLATE_TAG",
    "PLACEHOLDER_RESULT",
    "build_forked_messages",
    "is_fork_context",
]
