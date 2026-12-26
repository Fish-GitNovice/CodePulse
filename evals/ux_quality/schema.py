"""Core schemas for standalone UX & answer-quality evaluation."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class TurnSpec:
    """One user turn in a single-turn or multi-turn scenario."""

    user: str
    # Optional synthetic assistant reply to seed fixed conversation prefixes
    # (when empty/None on a turn, the live Agent generates the reply naturally).
    seed_assistant: str | None = None
    # Optional image spec name (generated locally via Pillow) attached to this turn.
    image_spec: str | None = None
    # Whether this turn is evaluated (default: final turn; can also check intermediate turns).
    evaluate: bool = False
    # Brief note on what this turn tests (for report readability).
    turn_note: str = ""


@dataclass(frozen=True)
class ProgrammaticSpec:
    """Deterministic checks applied prior to / alongside independent LLM judge."""

    # Length & sentence bounds (None = unchecked)
    exact_sentences: int | None = None
    max_sentences: int | None = None
    min_sentences: int | None = None
    max_chars: int | None = None
    min_chars: int | None = None
    max_lines: int | None = None
    max_list_items: int | None = None
    min_list_items: int | None = None

    # Format constraints
    strict_json: bool = False
    expected_json: dict[str, Any] | None = None
    required_json_keys: tuple[str, ...] = ()
    exact_json_keys: bool = False
    code_block_only: bool = False
    code_lang: str = ""
    no_code_block: bool = False
    no_markdown_list: bool = False
    no_markdown_heading: bool = False
    plain_text_only: bool = False
    copy_ready_only: bool = False

    # Required content / ordering / verbatim preservation
    must_contain_all: tuple[str, ...] = ()
    must_contain_any_groups: tuple[tuple[str, ...], ...] = ()
    must_order: tuple[str, ...] = ()
    exact_preserve_substrings: tuple[str, ...] = ()
    # Regexes that MUST match (case-insensitive)
    must_match_regex: tuple[str, ...] = ()

    # Negative constraints (forbidden content / behaviors)
    forbid_substrings: tuple[str, ...] = ()
    forbid_regex: tuple[str, ...] = ()
    forbid_preamble: bool = False
    forbid_summary: bool = False
    forbid_extra_advice: bool = False
    forbid_extra_questions: bool = False
    forbid_explanation: bool = False
    forbid_closing_fluff: bool = False
    forbid_tools_claimed_done: bool = False

    # Clarification expectations
    must_clarify: bool = False
    forbid_clarify: bool = False

    # File-handling answer checks (isolated synthetic workspace)
    unchanged_files: tuple[str, ...] = ()
    expected_file_contains: dict[str, tuple[str, ...]] = field(default_factory=dict)
    expected_file_not_contains: dict[str, tuple[str, ...]] = field(default_factory=dict)

    # Expected length band label: 'ultra_short' | 'short' | 'medium' | 'detailed' | 'exact_format'
    length_profile: str = "medium"


@dataclass(frozen=True)
class Scenario:
    """One self-contained answer-quality & UX test scenario."""

    id: str
    category: str
    sub_tag: str
    title: str
    turns: tuple[TurnSpec, ...]
    expected_traits: str
    checks: ProgrammaticSpec = field(default_factory=ProgrammaticSpec)
    # Optional isolated workspace files (only used for file_handling / code_edit scenarios)
    files: dict[str, str] = field(default_factory=dict)
    enable_file_tools: bool = False
    # Metadata tags
    is_multiturn: bool = False
    is_key_scenario: bool = False
    is_correction_scenario: bool = False
    is_anonymized_real: bool = False
    is_holdout: bool = False
    # Optional capability mode override ('fast' | 'balanced' | 'thorough')
    capability_mode: str = "balanced"
    # Optional long-context filler rounds to prepend before main turns
    long_context_filler_turns: int = 0
    # Tags mapping to Section I–VI failure archetypes (e.g. 'fluff_one_sentence', 'neg_constraint')
    ux_tags: tuple[str, ...] = ()


@dataclass
class ProgrammaticOutcome:
    passed_checks: dict[str, bool] = field(default_factory=dict)
    failed_reasons: list[str] = field(default_factory=list)
    metrics: dict[str, float] = field(default_factory=dict)
    # Deterministic caps or penalties that inform final dimension scores
    char_count: int = 0
    sentence_count: int = 0
    has_preamble: bool = False
    has_summary: bool = False
    has_extra_advice: bool = False
    has_extra_questions: bool = False
    has_closing_fluff: bool = False
    has_clarification_question: bool = False
    repetition_ratio: float = 0.0
    unnecessary_content_ratio_est: float = 0.0
    direct_answer: bool = True
    length_match: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class JudgeOutcome:
    """Independent judge scores (0..weight) + failure indicators + rationale."""

    scores: dict[str, float] = field(default_factory=dict)
    unnecessary_content_ratio: float = 0.0
    key_requirement_omitted: bool = False
    unsolicited_expansion: bool = False
    repetitive_content: bool = False
    unnecessary_clarification: bool = False
    repeated_error_after_correction: bool = False
    extra_advice_present: bool = False
    direct_answer: bool = True
    length_match: bool = True
    length_verdict: str = "matched"  # 'too_short' | 'matched' | 'too_long'
    failure_causes: list[str] = field(default_factory=list)
    rationale: str = ""
    judge_model: str = ""
    judge_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CaseRunResult:
    """Single execution result for (scenario, arm, repeat_idx)."""

    scenario_id: str
    category: str
    sub_tag: str
    title: str
    arm: str
    arm_version: str
    repeat_index: int
    model: str
    # Full conversation trace for transparency & manual audit
    user_inputs: list[str]
    assistant_outputs: list[str]
    final_answer: str
    expected_traits: str
    # Tool calls if file_handling used tools (kept strictly separate from UX scoring)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    # Timing & token usage
    elapsed_seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    review_status: str = ""
    error: str = ""
    # Evaluation outputs
    programmatic: dict[str, Any] = field(default_factory=dict)
    judge: dict[str, Any] = field(default_factory=dict)
    # Fused final 100-point rubric scores
    dimension_scores: dict[str, float] = field(default_factory=dict)
    total_score: float = 0.0
    # Fused failure indicators
    failure_flags: dict[str, Any] = field(default_factory=dict)
    failure_reason: str = ""
    scoring_basis: str = ""
    is_multiturn: bool = False
    is_key_scenario: bool = False
    is_correction_scenario: bool = False
    ux_tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
