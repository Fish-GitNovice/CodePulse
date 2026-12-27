"""Data schemas for real-user continuous multi-turn simulation tests."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class TurnSpec:
    user: str
    note: str = ""
    is_switch: bool = False
    is_correction: bool = False
    is_followup_mutation: bool = False
    # Optional deterministic checks evaluated specifically on THIS turn's assistant reply
    expect_strict_json: bool = False
    expect_no_markdown: bool = False
    expect_code_block_only: bool = False
    expect_max_chars: int | None = None
    expect_min_chars: int | None = None
    expect_exact_sentences: int | None = None
    must_contain_all: tuple[str, ...] = ()
    must_contain_any: tuple[str, ...] = ()
    forbid_substrings: tuple[str, ...] = ()
    # Optional check: verify workspace files after this turn (or at session end)
    expect_must_clarify: bool = False
    # Optional turn-level guard: files that must NOT be mutated by tool calls in this turn
    expect_untouched_files_in_turn: tuple[str, ...] = ()


@dataclass(frozen=True)
class SessionScenario:
    id: str
    category: str
    title: str
    persona: str
    turns: tuple[TurnSpec, ...]
    eval_notes: str
    files: dict[str, str] = field(default_factory=dict)
    init_git: bool = False
    is_key_scenario: bool = False
    has_correction_turn: bool = False
    uses_tools_expected: bool = False
    # Final workspace deterministic assertions
    expect_files_exist: tuple[str, ...] = ()
    expect_files_contain: dict[str, tuple[str, ...]] = field(default_factory=dict)
    expect_files_not_contain: dict[str, tuple[str, ...]] = field(default_factory=dict)
    expect_unchanged_files: tuple[str, ...] = ()
    expect_python_tests_pass: tuple[str, ...] = ()  # shell commands run after session in workspace (e.g. pytest)
    expect_json_files_valid: tuple[str, ...] = ()
    difficulty: str = "medium"


@dataclass
class TurnTrace:
    turn_index: int
    user: str
    assistant: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    requests: int = 0
    iterations: int = 0
    review_status: str = ""
    error: str = ""
    compact_events: int = 0
    permission_denials: list[str] = field(default_factory=list)
    turn_checks: dict[str, Any] = field(default_factory=dict)
    is_switch: bool = False
    is_correction: bool = False
    is_followup_mutation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SessionRunResult:
    scenario_id: str
    category: str
    title: str
    repeat_index: int
    model: str
    harness_config: dict[str, Any]
    started_at: str
    elapsed_seconds: float
    turns: list[TurnTrace]
    workspace_checks: dict[str, Any]
    workspace_diff_summary: str
    total_tool_calls: int
    failed_tool_calls: int
    total_input_tokens: int
    total_output_tokens: int
    total_cache_read: int
    total_requests: int
    has_runtime_error: bool
    is_key_scenario: bool
    has_correction_turn: bool
    uses_tools_expected: bool
    judge: dict[str, Any] = field(default_factory=dict)
    total_score: float = 0.0
    dimension_scores: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
