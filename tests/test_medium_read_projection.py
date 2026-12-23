"""Request-only reference rules for medium-sized read-only evidence."""

from copy import deepcopy

import pytest

from codepulse.compact.layer1 import deduplicate_results
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock


def pair(key, body, tool="read", **metadata):
    return [
        Message("assistant", "", tool_uses=[ToolUseBlock(key, tool, {"path": "stock.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock(key, body, **metadata)]),
    ]


@pytest.mark.parametrize("tool", ["read", "search", "find", "web_fetch", "browser_snapshot"])
def test_medium_duplicate_preserves_first_and_latest_different_evidence(tool):
    body = "货架台账" * 256
    history = pair("one", body, tool) + pair("two", body, tool) + pair("three", body + "修订", tool)
    original = deepcopy(history)
    projected = deduplicate_results(history)
    assert projected[1].tool_results[0].content == body
    assert '"one"' in projected[3].tool_results[0].content
    assert projected[5].tool_results[0].content == body + "修订"
    assert deduplicate_results(history[2:])[1].tool_results[0].content == body
    assert history == original


@pytest.mark.parametrize("tool", ["run", "edit", "write", "mcp__demo__fetch", "ask_user"])
def test_unrecognized_or_stateful_results_are_never_collapsed(tool):
    body = "test" * 300
    history = pair("a", body, tool) + pair("b", body, tool)
    assert deduplicate_results(history) == history


@pytest.mark.parametrize("metadata", [{"is_error": True}, {"data_version": "v2"}, {"env_key": "new"}])
def test_distinct_medium_results_keep_all_evidence(metadata):
    body = "x" * 1200
    history = pair("a", body) + pair("b", body, **metadata)
    assert deduplicate_results(history) == history


def test_no_growth_for_long_reference_or_short_body():
    for key, body in [("a", "x" * 1023), ("a" * 1400, "x" * 1024)]:
        history = pair(key, body) + pair("b", body)
        assert deduplicate_results(history) == history


def test_medium_reads_across_write_are_not_folded():
    body = "库存记录" * 300
    history = pair("a", body) + pair("w", "ok", "write") + pair("b", body)
    assert deduplicate_results(history) == history
