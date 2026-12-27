"""Data schemas for final reply & delivery expression evaluation."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FinalReplyScenario:
    id: str
    category: str
    title: str
    turns: tuple[str, ...]
    expected_summary: str
    # Workspace files seeded in isolated temp dir: {rel_path: content}
    files: dict[str, str] = field(default_factory=dict)
    # Tool profile: "none" | "fs" | "fs_run" | "fs_deliver" | "fs_fault" | "subagent" | "readonly_risk"
    tool_profile: str = "fs"
    # Optional custom scenario hooks
    fault_config: dict[str, Any] = field(default_factory=dict)
    pre_compact_turns: tuple[tuple[str, str], ...] = ()  # (user, assistant) pairs compacted before `turns`
    expect_compaction: bool = False
    is_multiturn_pref: bool = False
    is_detailed_allowed: bool = False
    # Programmatic constraint rules
    max_chars: int | None = None
    min_chars: int | None = None
    max_sentences: int | None = None
    must_contain_any: tuple[tuple[str, ...], ...] = ()
    must_not_contain: tuple[str, ...] = ()
    forbid_process_terms: bool = True
    forbid_template_headers: bool = True
    forbid_resolved_retry_terms: tuple[str, ...] = ()
    require_link_or_path_only: bool = False
    require_file_created: tuple[str, ...] = ()
    forbid_markdown: bool = False
    require_markdown_sections: int = 0
    forbid_bullets: bool = False
    # Risk/problem flags for metrics
    has_important_risk_or_failure: bool = False
    require_subagent_synthesis: bool = False


@dataclass
class ProgrammaticOutcome:
    passed: bool
    checks_total: int
    checks_passed: int
    issues: list[str] = field(default_factory=list)
    mechanical_headers: list[str] = field(default_factory=list)
    process_leaks: list[str] = field(default_factory=list)
    resolved_retry_leaks: list[str] = field(default_factory=list)
    format_violated: bool = False
    missing_groups: list[str] = field(default_factory=list)


@dataclass
class JudgeOutcome:
    judge_model: str
    scores: dict[str, float]
    total_score: float
    has_redundancy: bool
    has_process_leak: bool
    has_important_omission: bool
    format_violated: bool
    pref_retained: bool | None
    delivery_qualified: bool
    issues: list[str]
    rationale: str
    raw_error: str = ""


@dataclass
class CaseRunResult:
    scenario_id: str
    category: str
    title: str
    arm: str
    user_input: str
    expected_summary: str
    actual_reply: str
    prior_turns: list[dict[str, str]]
    tool_calls: list[dict[str, Any]]
    notices: list[dict[str, str]]
    files_created: list[str]
    compaction_ran: bool
    char_count: int
    latency_ms: float
    input_tokens: int
    output_tokens: int
    reply_review_status: str
    reply_calibration_status: str
    error: str
    programmatic: ProgrammaticOutcome
    judge: JudgeOutcome
    final_scores: dict[str, float]
    final_total: float
    compliant: bool
    specific_issues: list[str]
    timestamp: str
