"""Exercise optional hints at the request boundary, with no live model or tool calls."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from codepulse.agent import Agent, decision_evidence
from codepulse.agent.iteration_request import IterationRequestBuilder
from codepulse.agent.types import PlanMode
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile_scope
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.prompt import build_system_prompt, reminder
from codepulse.tool import new_default_registry

TABLE = "name,cost,value\na,4,10\nb,3,9"
GOAL = "预算 7，求最高收益并证明。"


@pytest.fixture(autouse=True)
def profile(monkeypatch):
    monkeypatch.setenv("CODEPULSE_DECISION_CHECK", "1")
    with harness_profile_scope("slim"):
        yield


@pytest.fixture
def check(monkeypatch):
    usage = StreamEnd(input_tokens=13, output_tokens=7, cache_read=3, cache_creation=2, input_includes_cache=True)
    verifier = AsyncMock(return_value=('{"proof":"<bound>"}', usage))
    monkeypatch.setattr(decision_evidence, "check_decision", verifier)
    return verifier


def result(history, tool, content, *, failed=False, **args):
    key = str(len(history))
    history.extend([
        Message("assistant", "", tool_uses=[ToolUseBlock(key, tool, {"path": "a.csv", **args})]),
        Message("user", "", tool_results=[ToolResultBlock(key, content, is_error=failed)]),
    ])


def request(goal, *, tool="", content=TABLE, failed=False, final=False, contract=None, exposed=("read", "write")):
    history = [Message("user", goal)]
    if tool:
        result(history, tool, content, failed=failed)
    defs = [{"name": t} for t in exposed]
    agent = SimpleNamespace(
        system=build_system_prompt(), _task_goal=goal, _task_updates=[], _first_probe=None,
        steering=SimpleNamespace(pending=False), plan=None, _trace=None, provider=object(),
        notification_fn=None, _tool_loading=None, _decision_guard="", _dispatch_hook=AsyncMock(),
        _last_user_text=lambda conv: goal, _build_iteration_reminder=lambda *a, **kw: "base",
        registry=SimpleNamespace(names=lambda: ["read", "write"]),
        _pending_file_acceptance=lambda completion: False,
        _select_iteration_tools=lambda mode: (defs, defs, ""),
    )
    state = SimpleNamespace(
        conv=SimpleNamespace(history=history), mode=PlanMode.NORMAL,
        progress=SimpleNamespace(has_new_result=bool(tool), discovery_exhausted=False),
        budget=SimpleNamespace(closing=False, warned=False, deadline=float("inf")),
        completion=SimpleNamespace(ui=SimpleNamespace(changed=False)), stalled=False, turn_contract=contract,
        work_updates=SimpleNamespace(reminder=lambda **kw: ""), decision_table=None,
        decision_report="", quantity_checkpoint="",
    )
    return IterationRequestBuilder(agent, state, 2 if tool else 1, final, 0, reminder.reply_strategy_reminder)


def prepare(builder):
    async def collect():
        return [event async for event in builder._prepare_reminders()]

    events = asyncio.run(collect())
    builder._select_tools()
    return events


@pytest.mark.parametrize("goal", ["写一行通知", "只输出 1 行标题", "Please reply in one line."])
def test_single_line_is_a_format_not_a_document_type(goal):
    builder = request(goal)
    prepare(builder)
    assert builder.reminder.count("单行成品") == 1


@pytest.mark.parametrize("goal", [
    "不要写一行通知，改用两段", "翻译“写一行通知”", "解释 `写一行通知` 的含义",
    "示例：\n~~~\n写一行通知\n~~~", "修改这一行代码", "每一行分别列出",
])
def test_examples_and_negations_are_not_output_constraints(goal):
    builder = request(goal)
    prepare(builder)
    assert "单行成品" not in builder.reminder


def test_json_contract_wins_over_prose_style():
    builder = request("写一行通知", contract=object())
    prepare(builder)
    assert "单行成品" not in builder.reminder


@pytest.mark.parametrize(("goal", "content", "failed", "expected"), [
    ("逐项列出人数", "合计8，甲3，其余乙", False, True),
    ("分别统计各组的记录数", "总计 20，已处理 8", False, True),
    ("不用逐项核对人数", "合计8，甲3", False, False),
    ("逐项列出数量", "读失败 404", True, False),
    ("完整列出件数", "没有数据", False, False),
    ("完整列出数量", "1\t姓名\n2\t甲", False, False),
    ("完整列出数量", "1\t合计 9\n2\t甲 3", False, True),
    ("完整列出函数名称", "def f1()", False, False),
])
def test_quantity_hint_requires_a_request_and_usable_data(goal, content, failed, expected):
    builder = request(goal, tool="read", content=content, failed=failed)
    prepare(builder)
    assert ("剩余数量" in builder.reminder) == expected


@pytest.mark.parametrize(("goal", "tool", "options", "expected"), [
    ("写完请回读", "write", {}, True),
    ("修改后重新读取", "edit", {}, True),
    ("Write and read back the file", "write", {}, True),
    ("Read background notes", "write", {}, False),
    ("写完不用回读", "write", {}, False),
    ("写完后不回读", "write", {}, False),
    ("写完后不再读回", "edit", {}, False),
    ("写完后回读就不必了", "write", {}, False),
    ("Write it. No read-back needed.", "write", {}, False),
    ("写完不提供证明，但要回读", "write", {}, True),
    ("请别回读文件", "write", {}, False),
    ("识别格式后写入并回读", "write", {}, True),
    ("把 `回读` 写到文件", "write", {}, False),
    ("写完回读", "write", {"failed": True}, False),
    ("写完回读", "read", {}, False),
    ("写完回读", "write", {"exposed": ("write",)}, False),
    ("写完回读", "write", {"final": True}, False),
])
def test_readback_respects_actual_changes_and_available_tools(goal, tool, options, expected):
    builder = request(goal, tool=tool, **options)
    prepare(builder)
    assert ("回读" in builder.reminder) == expected
    assert builder.exposed == set(options.get("exposed", ("read", "write")))


@pytest.mark.parametrize("goal", [
    "预算 7，求最高收益，无需证明。", "请翻译“预算 7，求最高收益并证明”。",
    "解释示例中的文字\n```\n预算 7，求最高收益并证明。\n```", "解释表 7 的最高收益字段。",
    "预算7，预算9，求最优并证明", "Find the best under budget 7 without proof or explanation.",
    "Find the best with budget 7. Do not explain why.", "预算 7，求最高收益，请勿证明。",
    "Explain suboptimal outcomes with budget 7.",
    "总预算7，最高收益是多少，证明就不用了。",
    "总预算7，求最优方案，不提供证明。",
    "Find the best under budget 7. No proof needed.",
    "Find the best with budget 7. An explanation is not required.",
])
def test_irrelevant_or_unsupported_input_never_starts_an_auxiliary_request(check, goal):
    builder = request(goal, tool="read")
    assert prepare(builder) == []
    check.assert_not_awaited()
    assert not builder.agent._decision_guard


@pytest.mark.parametrize("goal", [
    "预算7，求最高收益并证明，写完后不回读。",
    "预算7，求最高收益，证明不需要太长。",
    "Find the best with budget 7 and explain why. No read-back needed.",
])
def test_declining_readback_does_not_suppress_a_requested_proof(check, goal):
    builder = request(goal, tool="read")
    prepare(builder)
    check.assert_awaited_once()
    assert builder.agent._decision_guard


def test_decision_is_metered_once_escaped_and_not_reused_after_data_changes(check):
    builder = request(GOAL, tool="read")
    [event] = prepare(builder)
    assert event.usage_purpose == "decision_check"
    assert (event.input_tokens, event.output_tokens, event.cache_read, event.cache_write) == (13, 7, 3, 2)
    assert event.input_includes_cache
    assert r"\u003cbound\u003e" in builder.reminder
    assert builder.agent._decision_guard == '{"proof":"<bound>"}'
    builder.iteration += 1
    assert prepare(builder) == []
    assert builder.agent._decision_guard
    result(builder.state.conv.history, "read", TABLE.replace("10", "11"))
    assert prepare(builder) == []
    assert not builder.agent._decision_guard
    assert "bound" not in builder.reminder
    check.assert_awaited_once()


@pytest.mark.parametrize("reason", ["budget", "closing", "schema", "other_file", "invalid"])
def test_recheck_does_not_use_stale_constraints_or_spend_another_request(check, reason):
    builder = request(GOAL, tool="read")
    schema = dict(id="name", cost="cost", benefit="value", capacity=7, ordered=False, depends=[], excludes=[])
    check.return_value = (decision_evidence.certificate(decision_evidence.read_table(TABLE), schema, GOAL), None)
    prepare(builder)
    assert '"best":19' in builder.reminder
    result(builder.state.conv.history, "write", "updated")
    if reason == "budget":
        builder.state.budget.deadline = 0
    if reason == "closing":
        builder.final_round = True
    latest = TABLE.replace("10", "100")
    if reason == "schema":
        latest = latest.replace("value", "size")
    if reason == "invalid":
        latest = latest.replace("100", "unknown")
    result(builder.state.conv.history, "read", latest, path="b.csv" if reason == "other_file" else "a.csv")
    builder.iteration += 1
    assert prepare(builder) == []
    assert not builder.agent._decision_guard
    assert not builder.state.decision_report
    assert '"best":' not in builder.reminder
    check.assert_awaited_once()


def test_repeated_read_of_same_version_keeps_rows_but_changed_partial_read_does_not():
    builder = request(GOAL, tool="read")
    history = builder.state.conv.history
    history[-1].tool_results[0].data_version = "v1"
    result(history, "read", "already read")
    history[-1].tool_results[0].data_version = "v1"
    assert decision_evidence.evidence_table(GOAL, history) == decision_evidence.read_table(TABLE)
    result(history, "read", TABLE, limit=3)
    history[-1].tool_results[0].data_version = "v2"
    assert decision_evidence.evidence_table(GOAL, history) is None


@pytest.mark.parametrize(("tool", "args", "failed", "stale"), [
    ("write", {"path": "./a.csv"}, False, True),
    ("edit", {"path": "dir/../a.csv"}, False, True),
    ("apply_patch", {"patch": "*** Begin Patch\n*** Delete File: a.csv\n*** End Patch"}, False, True),
    ("apply_patch", {"patch": "*** Begin Patch\n*** Update File: a.csv\n*** Move to: b.csv\n@@\n-a\n+b\n*** End Patch"}, False, True),
    ("write", {"path": "other/a.csv"}, False, False),
    ("edit", {"path": "a.csv"}, True, False),
    ("apply_patch", {"patch": "*** Begin Patch\n*** Delete File: other.csv\n*** End Patch"}, False, False),
])
def test_only_successful_changes_to_the_source_retire_a_proof(check, tool, args, failed, stale):
    builder = request(GOAL, tool="read")
    prepare(builder)
    result(builder.state.conv.history, tool, "done", failed=failed, **args)
    builder.iteration += 1
    assert prepare(builder) == []
    assert bool(builder.agent._decision_guard) != stale
    assert bool(builder.state.decision_report) != stale
    assert ("bound" in builder.reminder) != stale
    check.assert_awaited_once()


def test_lookup_uses_latest_version_of_each_input_and_drops_deleted_sources():
    history = [Message("user", "按颜色汇总")]
    result(history, "read", "sku,color\nS9,blue\nS4,gold", path="colors.csv")
    result(history, "read", "unit,sku,count\nc,S9,1\nd,S4,3", path="items.csv")
    wrong = "color,count\nS9,1\nS4,3"
    assert decision_evidence.swapped_lookup(history, wrong)
    result(history, "edit", "done", path="./colors.csv")
    assert not decision_evidence.swapped_lookup(history, wrong)
    result(history, "read", "sku,color\nS9,red\nS4,blue", path="colors.csv")
    assert decision_evidence.swapped_lookup(history, wrong)
    result(history, "read", "sku,color\nS9,S9\nS4,S4", path="colors.csv")
    assert not decision_evidence.swapped_lookup(history, wrong)


def test_steering_during_verification_keeps_usage_but_discards_the_old_advice(check):
    builder = request(GOAL, tool="read")

    async def change_task(*_args):
        builder.agent.steering.pending = True
        return check.return_value

    check.side_effect = change_task
    [event] = prepare(builder)
    assert event.usage_purpose == "decision_check"
    assert not builder.agent._decision_guard
    assert not builder.state.decision_report
    assert "bound" not in builder.reminder


def test_byte_range_read_is_never_a_complete_table(check):
    builder = request(GOAL)
    result(builder.state.conv.history, "read", TABLE, byte_offset=0)
    builder.iteration = 2
    assert prepare(builder) == []
    check.assert_not_awaited()


@pytest.mark.parametrize("case", ["disabled", "default", "custom", "minimal", "plan", "steering", "update", "late", "final"])
def test_existing_gates_and_budget_are_respected(check, monkeypatch, case):
    with harness_profile_scope("minimal" if case == "minimal" else "slim"):
        builder = request(GOAL, tool="read", final=case == "final")
        if case == "disabled":
            monkeypatch.setenv("CODEPULSE_DECISION_CHECK", "0")
        if case == "default":
            monkeypatch.delenv("CODEPULSE_DECISION_CHECK")
        if case == "custom":
            builder.agent.system = "custom"
        if case == "plan":
            builder.state.mode = PlanMode.PLAN
        if case == "steering":
            builder.agent.steering.pending = True
        if case == "update":
            builder.agent._task_updates.append("改用新的预算")
        if case == "late":
            builder.state.budget.deadline = 0
        assert prepare(builder) == []
        check.assert_not_awaited()


def test_strategy_reads_user_turns_and_active_preferences_once(monkeypatch):
    history = [Message("user", "以后都用纯文本"), Message("assistant", "好"), Message("user", "介绍光合作用")]
    for name in ("_extract_user_texts", "_active_preferences"):
        monkeypatch.setattr(reminder, name, Mock(wraps=getattr(reminder, name)))
    assert "纯文本" in reminder.reply_strategy_reminder(history)
    reminder._extract_user_texts.assert_called_once()
    reminder._active_preferences.assert_called_once()


class ScriptedProvider:
    name = model = "local-test"
    context_window = 128_000

    def __init__(self, *steps):
        self.requests = []
        self.steps = iter(steps)

    async def stream(self, request):
        self.requests.append(request)
        step = next(self.steps)
        for event in step if isinstance(step, tuple) else (step,):
            yield event
        stop = "tool_calls" if isinstance(step, (ToolCallComplete, tuple)) else "end_turn"
        yield StreamEnd(stop_reason=stop, input_tokens=25, output_tokens=12)


async def execute(tmp_path, provider, goal):
    async def approve(_request):
        return "allow_once"

    conv = Conversation()
    conv.add_user(goal)
    agent = Agent(provider, new_default_registry(tmp_path), build_system_prompt(), permission_prompt=approve)
    events = [event async for event in agent.run(conv)]
    assert events[-1].done
    return conv, events


@pytest.mark.asyncio
async def test_real_write_and_read_only_prompt_once_and_do_not_pollute_history(tmp_path):
    provider = ScriptedProvider(
        ToolCallComplete("w", "write", {"path": "note.txt", "content": "content"}),
        ToolCallComplete("r", "read", {"path": "note.txt"}),
        TextDelta("文件内容为 content。"),
    )
    conv, _ = await execute(tmp_path, provider, "写入 note.txt 后回读核对内容。")
    assert (tmp_path / "note.txt").read_text(encoding="utf8") == "content"
    assert ["用户要求回读" in req.reminder for req in provider.requests] == [False, True, False]
    assert all("用户要求回读" not in msg.content for msg in conv.history)
    assert conv.history[-1].content == "文件内容为 content。"


@pytest.mark.asyncio
async def test_real_read_projection_and_local_proof_keep_usage_and_history_separate(tmp_path):
    (tmp_path / "items.txt").write_text(TABLE, encoding="utf8")
    provider = ScriptedProvider(
        ToolCallComplete("r", "read", {"path": "items.txt"}),
        TextDelta('{"id":"name","cost":"cost","benefit":"value","capacity":7,'
                  '"ordered":false,"depends":[],"excludes":[]}'),
        TextDelta("按项数分层，选 1 项最高 10，选 2 项最高 19。两项总成本 7，收益 19。"),
    )
    conv, events = await execute(tmp_path, provider, "读取 items.txt。" + GOAL)
    main, projection, final = provider.requests
    assert main.tools and not projection.tools and final.tools
    assert '"best":19' in final.reminder
    assert [e.input_tokens for e in events if e.usage_purpose == "decision_check"] == [25]
    assert all('"by_size"' not in msg.content for msg in conv.history)
    assert "收益 19" in conv.history[-1].content


SCHEDULE = "name,cost,value,due\na,4,10,7\nb,3,9,7"
SCHEMA = json.dumps(dict(id="name", cost="cost", benefit="value", due="due",
                         capacity=7, ordered=True, depends=[], excludes=[]))
SCHEDULE_GOAL = "读取 items.txt，把 b 的截止时刻改为3。按更新后的表排程，总预算7，求最高收益并证明，写入 plan.json。"


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["write", "edit", "apply_patch", "batch", "reread"])
async def test_first_correct_delivery_after_input_change_is_not_denied(tmp_path, mutation):
    source = tmp_path / "items.txt"
    source.write_text(SCHEDULE, encoding="utf8")
    updated = SCHEDULE.replace("b,3,9,7", "b,3,9,3")
    plan = {"steps": ["b", "a"], "times": [3, 7]}
    change = ToolCallComplete("w", "write", {"path": "./items.txt", "content": updated})
    if mutation == "edit":
        change = ToolCallComplete("w", "edit", {"path": str(source), "old_string": "b,3,9,7", "new_string": "b,3,9,3"})
    if mutation == "apply_patch":
        change = ToolCallComplete("w", "apply_patch", {
            "patch": "*** Begin Patch\n*** Update File: items.txt\n@@\n-b,3,9,7\n+b,3,9,3\n*** End Patch"
        })
    output = ToolCallComplete("out", "write", {"path": "plan.json", "content": json.dumps(plan)})
    reread = ToolCallComplete("r2", "read", {"path": "items.txt", "force": True})
    steps = [(change, output)] if mutation == "batch" else [change, output]
    if mutation == "reread":
        steps.insert(1, reread)
    provider = ScriptedProvider(
        ToolCallComplete("r", "read", {"path": "items.txt"}), TextDelta(SCHEMA),
        *steps, TextDelta("已检查。"), TextDelta("已检查。"),
    )
    conv, events = await execute(tmp_path, provider, SCHEDULE_GOAL)
    assert source.read_text(encoding="utf8").rstrip() == updated
    assert not [r.content for m in conv.history for r in m.tool_results if r.is_error]
    assert json.loads((tmp_path / "plan.json").read_text(encoding="utf8")) == plan
    assert sum(e.usage_purpose == "decision_check" for e in events) == 1
    assert '"first":["a","b"]' in provider.requests[2].reminder
    assert all('"first":["a","b"]' not in req.reminder for req in provider.requests[3:])
    if mutation == "reread":
        assert '"first":["b","a"]' in provider.requests[4].reminder


@pytest.mark.asyncio
async def test_changed_input_discards_old_total_and_rechecks_locally_only_after_full_read(tmp_path):
    (tmp_path / "items.txt").write_text(SCHEDULE, encoding="utf8")
    provider = ScriptedProvider(
        ToolCallComplete("r", "read", {"path": "items.txt"}), TextDelta(SCHEMA),
        ToolCallComplete("w", "write", {"path": "items.txt", "content": SCHEDULE.replace("10", "100")}),
        ToolCallComplete("p", "read", {"path": "items.txt", "limit": 2}),
        ToolCallComplete("r2", "read", {"path": "./items.txt", "force": True}),
        TextDelta("按项数分层，选 1 项最高 100，选 2 项最高 109。"),
    )
    _, events = await execute(tmp_path, provider, "读取 items.txt，把 a 的收益改为100。" + GOAL)
    assert '"best":19' in provider.requests[2].reminder
    assert all('"best":' not in req.reminder for req in provider.requests[3:5])
    assert '"best":109' in provider.requests[5].reminder
    assert sum(e.usage_purpose == "decision_check" for e in events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change_at", [None, 1, 2], ids=["unchanged", "during-projection", "during-delivery"])
async def test_write_guard_checks_input_version_even_when_size_and_mtime_match(tmp_path, change_at):
    source = tmp_path / "items.txt"
    source.write_text(SCHEDULE, encoding="utf8")
    original = source.stat()

    class ChangeBeforeDelivery(ScriptedProvider):
        async def stream(self, request):
            if len(self.requests) == change_at:
                source.write_text(SCHEDULE.replace("b,3,9,7", "b,3,9,3"), encoding="utf8")
                os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
            async for event in super().stream(request):
                yield event

    provider = ChangeBeforeDelivery(
        ToolCallComplete("r", "read", {"path": "items.txt"}), TextDelta(SCHEMA),
        ToolCallComplete("out", "write", {"path": "plan.json", "content": '{"steps":["b","a"],"times":[3,7]}'}),
        TextDelta("已检查。"), TextDelta("已检查。"),
    )
    conv, events = await execute(tmp_path, provider, "读取 items.txt，排程并写入 plan.json。" + GOAL)
    errors = [json.loads(r.content)["code"] for m in conv.history for r in m.tool_results if r.is_error]
    assert errors == (["decision_mismatch"] if change_at is None else [])
    assert (tmp_path / "plan.json").exists() == (change_at is not None)
    assert ('"best":19' in provider.requests[2].reminder) == (change_at != 1)
    assert sum(e.usage_purpose == "decision_check" for e in events) == 1


@pytest.mark.asyncio
async def test_full_reread_rejects_obsolete_plan_using_the_updated_schedule(tmp_path):
    (tmp_path / "items.txt").write_text(SCHEDULE, encoding="utf8")
    provider = ScriptedProvider(
        ToolCallComplete("r", "read", {"path": "items.txt"}), TextDelta(SCHEMA),
        ToolCallComplete("w", "write", {"path": "items.txt", "content": SCHEDULE.replace("b,3,9,7", "b,3,9,3")}),
        ToolCallComplete("r2", "read", {"path": "items.txt", "force": True}),
        ToolCallComplete("out", "write", {"path": "plan.json", "content": '{"steps":["a","b"],"times":[4,7]}'}),
        TextDelta("检查未通过。"), TextDelta("检查未通过。"),
    )
    conv, events = await execute(tmp_path, provider, SCHEDULE_GOAL)
    assert [json.loads(r.content)["code"] for m in conv.history for r in m.tool_results if r.is_error] == ["decision_mismatch"]
    assert not (tmp_path / "plan.json").exists()
    assert sum(e.usage_purpose == "decision_check" for e in events) == 1


@pytest.mark.asyncio
async def test_external_change_during_final_answer_does_not_trigger_stale_review(tmp_path):
    source = tmp_path / "items.txt"
    source.write_text(SCHEDULE, encoding="utf8")

    class ChangeBeforeAnswer(ScriptedProvider):
        async def stream(self, request):
            if len(self.requests) == 2:
                source.write_text(SCHEDULE.replace("10", "100"), encoding="utf8")
            async for event in super().stream(request):
                yield event

    provider = ChangeBeforeAnswer(
        ToolCallComplete("r", "read", {"path": "items.txt"}), TextDelta(SCHEMA),
        TextDelta("最优值为19。"), TextDelta("不应使用旧表追加复核。"),
    )
    await execute(tmp_path, provider, "读取 items.txt。" + GOAL)
    assert len(provider.requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["colors.csv", "data.csv", "other.txt"])
async def test_lookup_checks_both_input_versions_before_blocking_same_batch_write(tmp_path, target):
    (tmp_path / "colors.csv").write_text("sku,color\nS9,blue\nS4,gold", encoding="utf8")
    (tmp_path / "data.csv").write_text("unit,sku,count\nc,S9,1\nd,S4,3", encoding="utf8")
    (tmp_path / "other.txt").write_text("old", encoding="utf8")
    replacement = "sku,color\nS9,S9\nS4,S4" if target == "colors.csv" else "unit,num\nc,1\nd,3"
    provider = ScriptedProvider(
        ToolCallComplete("a", "read", {"path": "colors.csv"}),
        ToolCallComplete("b", "read", {"path": "data.csv"}),
        (
            ToolCallComplete("change", "write", {"path": target, "content": replacement}),
            ToolCallComplete("out", "write", {"path": "results.csv", "content": "color,count\nS9,1\nS4,3"}),
        ),
        TextDelta("已检查。"), TextDelta("已检查。"),
    )
    conv, _ = await execute(tmp_path, provider, f"读取 colors.csv 和 data.csv，更新 {target}，汇总到 results.csv。")
    errors = [json.loads(r.content)["code"] for m in conv.history for r in m.tool_results if r.is_error]
    assert errors == (["lookup_mismatch"] if target == "other.txt" else [])
    assert (tmp_path / target).read_text(encoding="utf8") == replacement
    assert (tmp_path / "results.csv").exists() == (target != "other.txt")
