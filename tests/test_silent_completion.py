"""End-of-turn checks when there is no checklist, plan, or progress language."""

import pytest

from codepulse.agent import PlanMode
from test_autonomous_execution import edit, read, reply, run_case
from test_tool_loading import call

GOAL = "请直接修复项目里订单小计偶尔出错的问题。"
SUMMARY = "计算过程中用错了运算符。"
SECOND = "先润色第一屏，再调整重试页，两处都直接改到文件里。"


@pytest.fixture(autouse=True)
def _legacy_profile(monkeypatch):
    # 本文件验证 legacy 模式的 inspect_gap / partial_edit 强制复核回滚契约。
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "legacy")


@pytest.mark.parametrize(
    "goal,answer",
    [
        (GOAL, SUMMARY),
        ("帮我直接润色项目里的欢迎文案。", "语气比较生硬。"),
        ("请修改项目中的导入逻辑。", "已修改完成。"),
        ("请帮我修改 task.txt里的小计。", "问题出在计算方式。"),
        ("直接优化代码里重复计算的地方。", "主要耗时来自遍历。"),
        ("Please fix the subtotal bug in this project.", "The formula uses addition."),
    ],
)
def test_read_only_diagnosis_of_a_change_request_gets_one_review(tmp_path, goal, answer):
    agent, requests, _, _ = run_case(tmp_path, [read(), reply(answer), edit(), reply("修改已保存。")], goal=goal)
    assert agent._continuation_recoveries == 1
    assert len(requests) == 4
    assert "自行判断" in requests[2].reminder
    assert "自行判断" not in requests[3].reminder
    assert (tmp_path / "task.txt").read_text() == "new"


@pytest.mark.parametrize(
    "goal,answer",
    [
        ("这个项目要怎么优化？", SUMMARY),
        ("请给出修改建议，先不要动手。", SUMMARY),
        ("请调整项目配置，先给我看改动内容，别写入。", SUMMARY),
        ("修改项目代码有什么影响", SUMMARY),
        ("能帮我直接修改项目吗", SUMMARY),
        ("请修复代码，仅在回复里贴出补丁。", SUMMARY),
        ("请直接修复项目里的错误，等我确认后再执行。", SUMMARY),
        ("先分析项目中修改后的行为。", SUMMARY),
        ("我只想知道这个项目是否需要修复。", SUMMARY),
        ("请解释直接修复项目代码有什么风险。", SUMMARY),
        ("只根据文件内容回答问题，给出可以直接替换的代码。", "代码如下。"),
        ("把这段话改得更友好，回复里给出新版本即可。", "您好。"),
        ("请检查并修复项目中存在的缺陷。", "已核实当前版本没有该问题，无需改动。"),
        (GOAL, "现有实现已满足要求。"),
        (GOAL, "目前无法复现这个问题。"),
        (GOAL, "需要你提供样本。"),
        (GOAL, "权限被拒绝。"),
        (GOAL, "请确认需要保留哪一种计价方式？"),
        ("Please review this code and suggest a fix.", "The formula uses addition."),
        ("If necessary, fix the code.", "No changes needed."),
        ("下面是引用。\n> 请直接修复项目中的错误。", SUMMARY),
        ("请判断下面这句话是否通顺。\n~~~\n请直接修复项目。\n~~~", SUMMARY),
    ],
)
def test_advice_noop_or_external_decision_never_starts_a_new_edit(tmp_path, goal, answer):
    agent, requests, _, _ = run_case(tmp_path, [read(), reply(answer)], goal=goal)
    assert not agent._continuation_recoveries and len(requests) == 2
    assert (tmp_path / "task.txt").read_text() == "old"


def test_stale_inspection_cannot_override_new_scope(tmp_path):
    agent, requests, _, _ = run_case(tmp_path, [read(), reply(SUMMARY)], goal=GOAL, update="改成只分析原因，别修改。")
    assert len(requests) == 2 and not agent._continuation_recoveries


@pytest.mark.parametrize("options", [{"mode": PlanMode.PLAN}, {"denied_tools": ["edit"]}])
def test_planning_or_denied_edit(tmp_path, options):
    agent, requests, _, _ = run_case(tmp_path, [read(), reply(SUMMARY)], goal=GOAL, **options)
    assert len(requests) == 2 and not agent._continuation_recoveries


def test_repeat_read_is_not_a_reason_for_endless_reviews(tmp_path):
    agent, requests, conv, event = run_case(tmp_path, [read(), reply(SUMMARY), read(), reply(SUMMARY)], goal=GOAL)
    assert agent._continuation_recoveries == 1 and len(requests) == 4
    assert event.task_status == "partial"
    assert conv.history[-1].completion_report["unfinished_reason"] == "inspect_gap"


def test_self_review_may_conclude_no_change_is_needed(tmp_path):
    agent, requests, _, event = run_case(
        tmp_path, [read(), reply(SUMMARY), reply("现有实现已经正确，无需修改。")], goal=GOAL
    )
    assert len(requests) == 3 and agent._continuation_recoveries == 1
    assert event.task_status == "completed" and (tmp_path / "task.txt").read_text() == "old"


def test_two_requested_destinations_and_only_first_one_edited(tmp_path):
    (tmp_path / "retry.txt").write_text("old")
    agent, requests, _, _ = run_case(
        tmp_path,
        [
            read(),
            edit(),
            reply("第一屏语气更自然了。"),
            call("read", {"path": "retry.txt"}),
            call("edit", {"path": "retry.txt", "old_string": "old", "new_string": "new"}),
            reply("两页都改好了。"),
        ],
        goal=SECOND,
    )
    assert agent._continuation_recoveries == 1 and len(requests) == 6
    assert (tmp_path / "retry.txt").read_text() == "new"
    assert (tmp_path / "task.txt").read_text() == "new"


def test_read_evidence_outlives_recent_receipts(tmp_path):
    lookups = [call("find", {"pattern": p}) for p in ("*.txt", "task.*", "t*.txt", "task.txt")]
    agent, requests, _, _ = run_case(
        tmp_path, [read(), *lookups, reply(SUMMARY), edit(), reply("已修复。")], goal=GOAL,
    )
    assert agent._continuation_recoveries == 1 and len(requests) == 8
    assert (tmp_path / "task.txt").read_text() == "new"


def test_one_file_receipt_conflicts_with_both_files_even_without_a_progress_report(tmp_path):
    agent, requests, _, event = run_case(
        tmp_path, [read(), edit(), reply("整体更自然了。"), reply("两个文件都更新好了。")],
        goal="请直接润色项目里的引导文案，两个文件都要改。",
    )
    assert len(requests) == 4 and agent._continuation_recoveries == 1
    assert event.task_status == "partial"
    assert agent.completion_report["unfinished_reason"] == "partial_edit"


def test_no_read_or_no_iteration_left(tmp_path):
    agent, requests, _, _ = run_case(tmp_path, [call("find", {"pattern": "*.txt"}), reply(SUMMARY)], goal=GOAL)
    assert len(requests) == 2 and not agent._continuation_recoveries
    agent, requests, _, event = run_case(tmp_path, [read(), reply(SUMMARY)], goal=GOAL, max_iterations=2)
    assert len(requests) == 2 and not agent._continuation_recoveries and event.task_status == "partial"


@pytest.mark.parametrize(
    "goal,answer",
    [
        ("请直接润色项目中的文案。", "文案已更新。"),
        (SECOND, "两处都已改好。"),
        ("请直接更新文件里的两处称呼。", "两处称呼已统一。"),
        (SECOND, "第一屏已调整，重试页已经符合要求，无需修改。"),
    ],
)
def test_do_not_count_tool_calls_as_requirements(tmp_path, goal, answer):
    agent, requests, _, _ = run_case(tmp_path, [read(), edit(), reply(answer)], goal=goal)
    assert len(requests) == 3 and not agent._continuation_recoveries
