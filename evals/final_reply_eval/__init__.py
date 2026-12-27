"""Standalone evaluation suite for Agent final reply & delivery expression quality."""

DIMENSION_WEIGHTS: dict[str, int] = {
    "conciseness": 15,
    "delivery": 15,
    "process_isolation": 15,
    "instruction_following": 15,
    "completeness": 15,
    "naturalness": 10,
    "multiturn_consistency": 10,
    "adaptability": 5,
}
assert sum(DIMENSION_WEIGHTS.values()) == 100
