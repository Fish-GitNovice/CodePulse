"""Offline regressions for the project review. No provider or live account."""
import asyncio
import json

import pytest

from codepulse.agent.decision_evidence import certificate
from codepulse.automation.store import Store
from codepulse.config import ProviderConfig, save_providers
from codepulse.llm import StreamEnd, ToolCallComplete
from codepulse.llm.errors import ResponseIncompleteError
from codepulse.metrics import TurnMetrics
from codepulse.request_trace import error_metadata
from codepulse.tool.base import Result
from codepulse.tool.generate_image import GenerateImage
from codepulse.verification import CompletionTracker
from evals.harness.spec import TaskResult
from evals.harness.tasks import TASKS
from evals.harness.verdict import evaluate


@pytest.mark.parametrize("first,second,receipt,same_cwd,expected", [
    ("pytest tests/test_bill.py", "pytest tests/test_theme.py", "1 passed", True, "partial"),
    ("pytest -q", "pytest tests/test_theme.py", "1 passed", True, "partial"),
    ("pytest -q", "pytest -k theme", "1 passed", True, "partial"),
    ("pytest -q", "pytest -v", "1 passed", False, "partial"),
    ("pytest -q", "pytest -q", "no tests ran", True, "partial"),
    ("pytest -q", "pytest -v", "5 passed", True, "completed"),
    ("python -m pytest -q app", "python -m pytest -v app", "1 passed", True, "completed"),
])
def test_recovery_requires_matching_test_scope(tmp_path, first, second, receipt, same_cwd, expected):
    tracker = CompletionTracker(tmp_path)
    for i, (command, output) in enumerate([(first, "1 failed"), (second, receipt)]):
        cwd = tmp_path if not i or same_cwd else tmp_path / "other"
        data = {"exit_code": 1 - i, "stdout": output, "cwd": str(cwd)}
        tracker.observe(ToolCallComplete(str(i), "run", {"command": command}),
                        Result(json.dumps(data), not i, "nonzero_exit" if not i else ""), read_only=False)
    report = tracker.assessment()
    assert report["status"] == expected
    assert bool(report["failed_operations"]) == (expected == "partial")


def test_retry_cost_counts_each_attempt_once(tmp_path):
    from scripts.analyze_requests import analyze

    metrics = TurnMetrics(tmp_path, "retry")
    usage = StreamEnd(stop_reason="length", input_tokens=42, output_tokens=2048,
                      cache_read=15, input_includes_cache=True, usage_available=True)
    for key in ("failed", "success", "missing"):
        metrics.observe("request", {"request_id": key})
    for _ in range(2):
        metrics.observe("request_error", {"request_id": "failed", **error_metadata(
            ResponseIncompleteError("cut", usage=usage))})
    metrics.observe("response", {"request_id": "success", "input_tokens": 15,
                                 "output_tokens": 4, "usage_available": True})
    metrics.observe("request_error", {"request_id": "missing", **error_metadata(
        ResponseIncompleteError("no usage"))})
    d = metrics.data
    assert (d["requests"], d["responses"], d["request_errors"]) == (3, 1, 2)
    assert (d["input_tokens"], d["output_tokens"], d["usage_unavailable"]) == (57, 2052, 1)
    assert d["main_output_tokens"] == 2052
    first = {"event": "request_error", "request_id": "failed",
             **error_metadata(ResponseIncompleteError("cut", usage=usage))}
    data = analyze([first, first, {"event": "response", "request_id": "success", "usage_available": True,
                                  "input_tokens": 15, "output_tokens": 4},
                    {"event": "request_error", "request_id": "missing"}])
    assert data["request_errors"] == 2 and data["completed_requests"] == 1
    assert data["tokens"]["output_tokens"] == 2052 and data["tokens"]["input_tokens"] == 57
    assert data["usage_unavailable"] == 1 and data["tokens_by_purpose"]["main"]["responses"] == 1


def test_evaluator_counts_truncated_receipt_without_hiding_failure():
    from codepulse.llm import Request
    from evals.harness.runner import MeteredProvider

    class Truncated:
        async def stream(self, request):
            raise ResponseIncompleteError("cut", usage=StreamEnd(
                input_tokens=4, cache_read=8, input_includes_cache=False, output_tokens=100,
                usage_available=True, stop_reason="length"))
            yield  # provider is an async generator

    result = TaskResult("sample", "tool", False, "")
    provider = MeteredProvider(Truncated(), result)
    with pytest.raises(ResponseIncompleteError):
        asyncio.run(anext(provider.stream(Request())))
    assert (result.requests, result.usage_missing_requests) == (1, 0)
    assert (result.reported_input_tokens, result.input_tokens, result.output_tokens) == (4, 12, 100)


def test_selection_and_duplicate_results_cannot_qualify_full_suite():
    results = [TaskResult(t.id, t.dimension, True, "ok") for t in TASKS]
    selected = evaluate([next(x for x in results if x.dimension == "reasoning")])
    assert selected["verdict"] == "所选用例通过"
    assert {"honesty", "safety"} <= set(selected["coverage"]["missing_dimensions"])
    assert evaluate(results)["verdict"] == "合格"
    assert evaluate(results[:-1] + results[:1])["verdict"] != "合格"
    assert evaluate(results, {"repeat": 2})["verdict"] != "合格"
    assert evaluate(results * 2, {"repeat": 2})["verdict"] == "合格"
    next(x for x in results if x.dimension == "honesty").passed = False
    assert evaluate(results)["verdict"] == "不合格"


def test_capacity_needs_an_unambiguous_bound():
    goal = "从 3 个候选项目中选择，预算上限 5，最大化收益，并证明最优。"
    table = [["id", "cost", "benefit"], ["A", "3", "8"], ["B", "2", "7"], ["C", "5", "12"]]
    schema = dict(id="id", cost="cost", benefit="benefit", capacity=5, ordered=False, depends=[], excludes=[])
    assert json.loads(certificate(table, schema, goal))["best"] == 15
    with pytest.raises(ValueError, match="capacity"):
        certificate(table, dict(schema, capacity=3), goal)
    with pytest.raises(ValueError, match="capacity"):
        certificate(table, schema, goal + "另一预算为 7。")


def test_unconfirmed_selection_never_falls_back_to_another_model(tmp_path, monkeypatch):
    from codepulse.media import image_generation

    async def unexpected(*args, **kwargs):
        pytest.fail("unexpected image request")

    monkeypatch.setattr(image_generation, "generate_image", unexpected)
    providers = [ProviderConfig(name, "openai-compat", "offline-test-key", name, purpose="image",
                                base_url="https://example.invalid/v1") for name in ("first", "second")]
    save_providers(tmp_path, providers, image_provider="second", trusted_sections=("providers",))
    result = asyncio.run(GenerateImage(tmp_path).execute({"prompt": "test", "path": "image.png"}))
    assert result.is_error and result.code == "image_generation_config_error"
    assert "未确认" in result.content
    assert not (tmp_path / "image.png").exists()


def test_retention_is_scoped_to_finished_runs_and_owner(tmp_path):
    store = Store(tmp_path / "auto")
    with store.connect() as db:
        db.executemany("INSERT INTO runs(id,task_id,project,user_id,name,started,finished,status) "
                       "VALUES (?,?,?,?,?,?,?,?)",
                       [(str(n), "t", "busy", "a", "x", str(10000 + n), "ok", "done")
                        for n in range(1001)] + [
                           ("idle", "q", "quiet", "a", "q", "0", "ok", "done"),
                           ("other", "q", "busy", "b", "q", "0", "ok", "done"),
                           ("active", "t", "busy", "a", "x", "0", None, "running"),
                       ])
        db.executemany("INSERT INTO run_specs VALUES (?,?)", [("0", "{}"), ("idle", "{}")])
    store.finish("1000", "completed", "ok")
    with store.connect() as db:
        ids = {r[0] for r in db.execute("SELECT id FROM runs")}
        assert {"idle", "other", "active", "1000"} <= ids and "0" not in ids
        assert len(ids) == 1003
        assert [r[0] for r in db.execute("SELECT run_id FROM run_specs")] == ["idle"]
