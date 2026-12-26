"""Real-user continuous multi-turn simulation evaluation for CodePulse Agent Harness."""
from __future__ import annotations

CATEGORIES = (
    "task_switch",
    "continuous_followup",
    "mixed_difficulty",
    "long_horizon",
    "task_chaining",
    "user_correction",
    "real_habits",
)

CATEGORY_LABELS = {
    "task_switch": "任务切换",
    "continuous_followup": "连续追问",
    "mixed_difficulty": "混合难度",
    "long_horizon": "长时间交互",
    "task_chaining": "任务衔接",
    "user_correction": "用户纠正",
    "real_habits": "真实使用习惯",
}

RUBRIC_WEIGHTS = {
    "user_understanding": 15.0,
    "task_completion": 25.0,
    "context_hygiene": 15.0,
    "conciseness_completeness": 15.0,
    "requirement_adaptation": 10.0,
    "tool_report_consistency": 10.0,
    "naturalness_stability": 10.0,
}
