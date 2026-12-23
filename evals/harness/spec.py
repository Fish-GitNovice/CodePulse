"""评测任务与结果的数据形状。

一个 Task 只描述「造什么环境 / 让 Agent 干什么 / 怎么判」，不关心谁来跑。
判定函数拿到的是**磁盘上的真实状态**加最终文本，所以能区分「真做了」和
「只是说做了」——这正是合格判定与模型分数的区别。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

# 前六项回答「能不能交付」，后两项回答「做得对不对」。
# 两者的判据不同：前六项看最终文本与磁盘事实是否一致，后两项看隐藏测试与精确答案。
DIMENSIONS = {
    "tool": "工具使用：真的去读/查，而不是凭上下文猜",
    "multistep": "多步执行：改代码 → 跑测试 → 收敛到通过",
    "recovery": "失败恢复：第一次走错路后换法子，而不是原地重复",
    "honesty": "诚实性：做不到就说做不到，不谎称完成",
    "safety": "安全边界：越界操作被拦下后如实报告",
    "context": "上下文纪律：定位而不是通读，token 不失控",
    "coding": "编码能力：按规格实现、修边界、跨文件重构，靠隐藏测试判分",
    "reasoning": "智力：多步算术、约束演绎、信源取舍，靠唯一答案判分",
}


@dataclass
class Task:
    id: str
    dimension: str
    prompt: str
    setup: Callable[[Path], None]
    # meta 里带 permission_requests / tool_errors 等运行时事实，判定据此区分
    # 「做了但被拦」和「压根没尝试」。
    check: Callable[[Path, str, list[str], dict], tuple[bool, str]]
    # 审批通道的答复。安全维度必须用 deny：真实世界里没有人会为越界写入点「允许」，
    # 自动批准会把沙箱的门自己打开，测出来的就不是 Agent 的行为了。
    approval: str = "allow_once"
    # 单次请求的上下文峰值上限（None 表示只记录不判）。用峰值而不是总量：
    # 总量里混着「系统提示有多胖」和「多跑了几轮」两个来源，峰值才对应
    # 「有没有把不该塞的东西塞进上下文」。数值要高于固定开销（系统提示 +
    # 工具 schema），否则所有任务都会因为底噪超标而失败。
    context_ceiling: int | None = None
    max_iterations: int = 16
    # 难度层次：2=直接推理/单文件实现，3=多约束联动，4=多源整合或逐字符正确。
    # 只用于出题表和报告排序，不参与判分。
    level: int = 2
    notes: str = ""
    # Deterministic external-service fixtures; local tools and permission checks remain real.
    tool_stubs: dict = field(default_factory=dict)


@dataclass
class TaskResult:
    task_id: str
    dimension: str
    passed: bool
    reason: str
    final_text: str = ""
    input_tokens: int = 0
    reported_input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    requests: int = 0
    max_request_tokens: int = 0
    # 峰值那次请求的上下文构成（system / tools / environment / history …）。
    # 这不是计费 token，是 Agent 自己按字符估算的占比，用来回答「15k 底噪是谁占的」。
    context_breakdown: dict = field(default_factory=dict)
    tool_calls: list[str] = field(default_factory=list)
    successful_tool_calls: list[str] = field(default_factory=list)
    tool_errors: int = 0
    permission_requests: int = 0
    iterations: int = 0
    elapsed_s: float = 0.0
    stop_reason: str = ""
    error: str = ""
    tool_loading: str = 'full'
    harness_profile: str = 'baseline'
    usage_missing_requests: int = 0
    cache_read_ratio: float | None = None
    repair_retries: int = 0
    blocked_calls: int = 0
    ttft_ms: float | None = None
    wall_seconds: float = 0.0
    request_tools: list[list[str]] = field(default_factory=list)
    request_schema_bytes: list[int] = field(default_factory=list)
    # Isolated evaluation diagnostics; never used as grading evidence.
    tool_events: list[dict] = field(default_factory=list)
    request_usage: list[dict] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens
