"""Regression coverage for progress-only turns and evidence of requested checks."""

from __future__ import annotations

import asyncio

import pytest

from codepulse.agent import Agent, PlanMode
from codepulse.agent.continuation_guard import detect_premature_stop
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry
from test_tool_loading import Provider, call


GOAL = "读取任务清单，逐一完成全部修改，用 verify_task 核对结果。"
PROGRESS = "第一处已查完，其他两处还没处理。"
DONE = "已完成全部修改并通过验收。"


def reply(text):
    return [TextDelta(text), StreamEnd(stop_reason="stop")]


def run_case(tmp_path, scripts, goal=GOAL, mode=PlanMode.NORMAL, update="", **opts):
    (tmp_path / "task.txt").write_text("old", encoding="utf8")
    provider = Provider(scripts)
    agent = Agent(
        provider,
        new_default_registry(tmp_path),
        cwd=str(tmp_path),
        permission_engine=PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "user"),
        tool_loading="adaptive",
        **opts,
    )
    conv = Conversation()
    conv.add_user(goal)

    async def collect():
        events = []
        sent = False
        async for event in agent.run(conv, mode):
            assert not event.err
            events.append(event)
            if update and not sent and event.tool and event.tool.result:
                assert agent.steer(update)
                sent = True
        return events

    events = asyncio.run(collect())
    assert events[-1].done
    return agent, provider.requests, conv, events[-1]


def read():
    return call("read", {"path": "task.txt"})


def edit(old="old", new="new"):
    return call("edit", {"path": "task.txt", "old_string": old, "new_string": new})


def check(value="new"):
    return call("verify_task", {"checks": [{"kind": "file_contains", "path": "task.txt", "contains": value}]})


@pytest.mark.parametrize(
    "text",
    [
        PROGRESS,
        "第一组已更新，第二组尚未处理。请回复「接着」。",
        "已经查完明细，汇总还没做。",
        "前两项已完成，还剩 3 项未完成。",
        "还没修复剩余的问题。输入“继续”我再处理。",
        "I finished the first part. I still need to check the rest.",
    ],
)
def test_progress_is_not_a_delivery(text):
    result = detect_premature_stop(text, had_tools=True, goal=GOAL)
    assert result and result.reason == "unfinished_execution"


@pytest.mark.parametrize(
    ("goal", "text"),
    [
        ("只检查修改进展，列出未完成项。", PROGRESS),
        ("查完第一批就停下，等我确认。", "第一批已完成，下一步我会继续查询。"),
        ("检查项目，列出尚未处理的缺陷，不要修改。", PROGRESS),
        ("只读审查，不要执行修复。", PROGRESS),
        ("解释这个例子。", PROGRESS),
        (GOAL, "已更新，其他两项还没做。需要你选择保留哪个版本。"),
        (GOAL, "已更新，其他几处尚未处理。需要登录后才能继续。"),
        (GOAL, "第一批已修改，第二批尚未完成。缺少凭据。"),
        (GOAL, "已完成需求。可选的界面优化还没做。"),
        (GOAL, "之前汇总还没做，现在已完成并验收通过。"),
        (GOAL, "已完成，待处理记录数量为 0。"),
        (GOAL, "已完成。\n> 第一处已查完，其他两处还没处理。"),
        (GOAL, "已完成。\n~~~\n第一处已查完，其他两处还没处理。\n~~~"),
        (GOAL, "已完成，原文是 `还有两项还没做`。"),
        (GOAL, "已完成，必要检查全部通过。"),
    ],
)
def test_reports_permissions_and_optional_work_do_not_authorize_more_work(goal, text):
    assert detect_premature_stop(text, had_tools=True, goal=goal) is None


@pytest.mark.parametrize("update", ["", "接着", "进度怎么样？"])
def test_progress_then_omitted_verification_recover_without_user_turn(tmp_path, update):
    agent, requests, conv, event = run_case(
        tmp_path, [read(), reply(PROGRESS), edit(), reply("改好了。"), check(), reply(DONE)], update=update
    )
    assert len(requests) == 6
    assert "上次仅汇报了进度" in requests[2].reminder
    assert "尚无本次改动后的验收回执" in requests[4].reminder
    assert "上次仅汇报了进度" not in requests[4].reminder
    assert "尚无本次改动后的验收回执" not in requests[5].reminder
    assert agent._continuation_recoveries == 2
    assert conv.history[-1].content == DONE
    assert event.task_status == "completed"
    assert (tmp_path / "task.txt").read_text(encoding="utf8") == "new"


def test_repeat_without_new_tool_evidence_stops_as_partial_and_persists(tmp_path):
    agent, requests, conv, event = run_case(tmp_path, [read(), reply(PROGRESS), reply(PROGRESS)])
    assert len(requests) == 3
    assert event.task_status == "partial"
    assert agent.completion_report["unfinished_reason"] == "unfinished_execution"
    assert conv.history[-1].completion_report["status"] == "partial"


def test_last_iteration_marks_partial_instead_of_starting_an_extra_round(tmp_path):
    _, requests, _, event = run_case(tmp_path, [read(), reply(PROGRESS)], max_iterations=2)
    assert len(requests) == 2 and event.task_status == "partial"


def test_explicit_check_repeats_only_after_later_change(tmp_path):
    agent, requests, _, event = run_case(
        tmp_path,
        [read(), edit(), check(), edit("new", "last"), reply("更新了。"), check("last"), reply(DONE)],
        goal="将 task.txt 从 old 改为 new，再改成 last，两次都用 verify_task 核验。",
    )
    assert len(requests) == 7 and agent._continuation_recoveries == 1
    assert event.task_status == "completed"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"goal": "更新文件，暂时不用 verify_task。"},
        {"goal": "更新文件，verify_task 可选。"},
        {"goal": "更新文件，不需要额外验收。"},
        {"goal": "更新文件。\n```\n示例：用 verify_task\n```"},
        {"update": "取消核验，到此为止。"},
        {"denied_tools": ["verify_task"]},
    ],
)
def test_no_forced_check_if_not_requested_or_not_available(tmp_path, kwargs):
    agent, requests, _, _ = run_case(tmp_path, [read(), edit(), reply("已写入。")], **kwargs)
    assert len(requests) == 3 and agent._continuation_recoveries == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mode": PlanMode.PLAN},
        {"goal": "先读清单，等我确认后再修改。"},
        {"update": "先停下，等我确认。"},
    ],
)
def test_stop_boundary_overrides_execution_language(tmp_path, kwargs):
    _, requests, _, _ = run_case(tmp_path, [read(), reply(PROGRESS)], **kwargs)
    assert len(requests) == 2


def test_early_progress_does_not_resurrect_unrelated_tools(tmp_path):
    _, requests, _, _ = run_case(tmp_path, [reply(PROGRESS)])
    assert len(requests) == 1


def test_output_brevity_does_not_cancel_execution():
    stop = detect_premature_stop(
        "第一步已完成。回复「继续」我再做第二步。",
        had_tools=True,
        goal="逐项完成清单，不用等我回复，最后只给出总数。",
    )
    assert stop and stop.reason == "unfinished_execution"


def test_negation_in_another_clause_does_not_cancel_user_check():
    stop = detect_premature_stop(
        "已更新。", goal="不要动其他文件，用 verify_task 核对总数。", had_tools=True, pending_file_check=True
    )
    assert stop and stop.reason == "requested_verification"


def test_explicit_cancellation_supersedes_earlier_check():
    assert (
        detect_premature_stop(
            "已保存。", goal="用 verify_task 核对总数。改为不用 verify_task。", had_tools=True, pending_file_check=True
        )
        is None
    )


def test_unverified_file_is_not_hidden_by_another_files_success(tmp_path):
    (tmp_path / "second.txt").write_text("old", encoding="utf8")
    agent, requests, _, event = run_case(
        tmp_path,
        [
            read(),
            call("read", {"path": "second.txt"}),
            edit(),
            call("edit", {"path": "second.txt", "old_string": "old", "new_string": "new"}),
            check(),
            reply("两个文件已更新。"),
            call("verify_task", {"checks": [{"kind": "file_contains", "path": "second.txt", "contains": "new"}]}),
            reply(DONE),
        ],
        goal="将 task.txt 和 second.txt 都改为 new。用 verify_task 分别核验这两个文件。",
    )
    assert agent._continuation_recoveries == 1
    assert "second.txt" in requests[-2].reminder
    assert event.task_status == "completed"


@pytest.mark.parametrize("scope", ["只核验 task.txt", "核验 task.txt", "仅检查 task.txt"])
def test_requested_subset_is_not_expanded_to_every_file(tmp_path, scope):
    (tmp_path / "second.txt").write_text("old", encoding="utf8")
    agent, requests, _, _ = run_case(
        tmp_path,
        [
            read(),
            call("read", {"path": "second.txt"}),
            edit(),
            call("edit", {"path": "second.txt", "old_string": "old", "new_string": "new"}),
            check(),
            reply("已按要求核对 task.txt。"),
        ],
        goal=f"修改两个文件，使用 verify_task {scope}。",
    )
    assert len(requests) == 6 and not agent._continuation_recoveries


def test_inline_value_does_not_hide_explicit_check(tmp_path):
    _, requests, _, event = run_case(tmp_path, [read(), edit(), reply("`new`"), check(), reply("`new`")])
    assert len(requests) == 5 and event.task_status == "completed"


def test_read_only_task_can_continue_without_permission_to_modify(tmp_path):
    agent, requests, _, event = run_case(
        tmp_path,
        [read(), reply("第一批已查完，剩下两批还没查。"), read(), reply("已汇总。")],
        goal="逐批查询并汇总全部结果，不要修改文件。",
    )
    assert len(requests) == 4 and agent._continuation_recoveries == 1
    assert "只读" in requests[2].reminder
    assert event.task_status == "completed"


@pytest.mark.parametrize(
    "goal",
    [
        "逐批查询并汇总，不要修改文件。查完第一批后暂停。",
        "逐批查询并汇总，不要修改文件。等我确认后再继续。",
        "列出逐批查询脚本的修改计划，不要修改文件。",
    ],
)
def test_read_only_scope_preserves_stop_and_planning_boundaries(goal):
    assert detect_premature_stop("第一批已查完，剩下两批还没查。", goal=goal, had_tools=True) is None


def test_inspection_is_not_delivery_when_an_authorized_edit_is_announced(tmp_path):
    agent, requests, _, event = run_case(
        tmp_path,
        [read(), reply("已读完文件。下一步是修改并验收。"), edit(), check(), reply(DONE)],
        goal="将 task.txt 的 old 改为 new，使用 verify_task 核验。",
    )
    assert event.task_status == "completed" and len(requests) == 5
    assert agent._continuation_recoveries == 1
    assert (tmp_path / "task.txt").read_text() == "new"


@pytest.mark.parametrize(
    ("goal", "answer"),
    [
        ("说明如何修改文件。", "下一步是修改配置。"),
        ("只要修改计划。", "下一步是修改配置。"),
        ("把任务修改好。", "内容已符合要求，无需修改。"),
        ("将 task.txt 改成 old。", "已经是 old 了。下一步是修改可选配置。"),
        ("请先读文件，等我确认再修改。", "已读取。下一步是修改文件。"),
        ("检查文件，禁止编辑。", "已读取。下一步是编辑配置。"),
        ("修改文件。", "已读完。下一步是修改。需要你选择保留哪个版本。"),
    ],
)
def test_read_does_not_imply_edit_authorization_or_necessity(tmp_path, goal, answer):
    agent, requests, _, _ = run_case(tmp_path, [read(), reply(answer)], goal=goal)
    assert not agent._continuation_recoveries and len(requests) == 2
    assert (tmp_path / "task.txt").read_text() == "old"


def test_no_edit_tool_means_no_call_to_action_after_inspection(tmp_path):
    agent, requests, _, _ = run_case(
        tmp_path, [read(), reply("下一步是修改文件。")], goal="修改 task.txt。", denied_tools=["edit"]
    )
    assert len(requests) == 2 and not agent._continuation_recoveries


def test_a_failed_check_is_not_treated_as_a_missing_call(tmp_path):
    agent, requests, _, event = run_case(
        tmp_path,
        [read(), edit(), check("absent"), reply("核对不通过。")],
        goal="更新文件，用 verify_task 分别核验所有文件。",
    )
    assert not agent._continuation_recoveries and len(requests) == 4
    assert event.task_status == "partial"
