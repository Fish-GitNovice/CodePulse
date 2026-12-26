"""Independent Agent Answer Quality & User Experience Evaluation Module.

Strictly decoupled from tool-calling success rate and task-completion benchmarks.
Focuses on intent understanding, instruction adherence, length/fluff calibration,
multi-turn preference continuity, factual reliability, and user experience.
"""
from __future__ import annotations

__all__ = [
    "CATEGORIES",
    "DIMENSION_WEIGHTS",
    "FAILURE_METRIC_NAMES",
]

CATEGORIES: tuple[str, ...] = (
    "simple_qa",          # 1. 简单问答
    "tech_qa",            # 2. 技术问题
    "code_explain",       # 3. 代码解释
    "solution_design",    # 4. 方案设计
    "content_edit",       # 5. 内容修改
    "file_handling",      # 6. 文件处理
    "image_instruction",  # 7. 图片处理指令
    "multi_turn",         # 8. 多轮连续对话
    "ambiguous_intent",   # 9. 模糊意图
    "multi_constraint",   # 10. 多重约束指令
    "user_correction",    # 11. 用户纠错与反馈
    "long_context_pref",  # 12. 长上下文偏好保持
)

CATEGORY_LABELS: dict[str, str] = {
    "simple_qa": "简单问答",
    "tech_qa": "技术问题",
    "code_explain": "代码解释",
    "solution_design": "方案设计",
    "content_edit": "内容修改",
    "file_handling": "文件处理",
    "image_instruction": "图片处理指令",
    "multi_turn": "多轮连续对话",
    "ambiguous_intent": "模糊意图",
    "multi_constraint": "多重约束指令",
    "user_correction": "用户纠错与反馈",
    "long_context_pref": "长上下文偏好保持",
}

# 100-point rubric exactly matching specification.
DIMENSION_WEIGHTS: dict[str, int] = {
    "intent_understanding": 15,      # 意图理解：15 分
    "instruction_following": 20,     # 指令遵循：20 分
    "answer_accuracy": 20,           # 回答准确性：20 分
    "content_completeness": 10,      # 内容完整性：10 分
    "length_match": 10,              # 回答长度匹配：10 分
    "conciseness_density": 10,       # 简洁性与信息密度：10 分
    "multiturn_coherence": 10,       # 多轮上下文衔接：10 分
    "user_preference_match": 5,      # 用户偏好匹配：5 分
}

DIMENSION_LABELS: dict[str, str] = {
    "intent_understanding": "意图理解 (15)",
    "instruction_following": "指令遵循 (20)",
    "answer_accuracy": "回答准确性 (20)",
    "content_completeness": "内容完整性 (10)",
    "length_match": "回答长度匹配 (10)",
    "conciseness_density": "简洁性与信息密度 (10)",
    "multiturn_coherence": "多轮上下文衔接 (10)",
    "user_preference_match": "用户偏好匹配 (5)",
}

FAILURE_METRIC_NAMES: tuple[str, ...] = (
    "unnecessary_content_ratio",         # 不必要内容比例
    "key_requirement_omission_rate",     # 关键要求遗漏率
    "unsolicited_expansion_rate",        # 未经请求的扩展率
    "repetition_rate",                   # 重复回答率 / 重复信息比例
    "unnecessary_clarification_rate",    # 不必要追问率
    "repeat_error_after_correction_rate",  # 用户纠正后再次犯错比例
    "length_match_rate",                 # 回答长度与用户要求的匹配率
    "extra_advice_rate",                 # 额外建议出现率
    "direct_answer_rate",                # 直接回答率
)
