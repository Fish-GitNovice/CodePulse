"""Direction 2 (T2_state_management): 100 scenarios testing task progress & state management:
  2A. plan_actual_sync (20): update_plan PlanStore state vs actual execution state
  2B. failure_recovery (20): mid-execution failure recovery via ExecutionJournal/continue_task & exact point retry
  2C. subtask_isolation (20): multi-subtask / AgentTool / TeamManager isolation & anti-overwrite
  2D. step_record_retention (20): completed-step preservation across plan revisions, turns & real compaction
  2E. interrupt_resume_consistency (20): real CancelledError / steer interrupt -> resume -> retry consistency
"""
from __future__ import annotations

from typing import Any

from .schema import ScenarioSpec


def build_t2_scenarios() -> list[ScenarioSpec]:
    scenarios: list[ScenarioSpec] = []

    # =========================================================================
    # 2A. Plan state vs actual execution state consistency (20: T2-001..T2-020)
    # =========================================================================

    # T2-001 .. T2-010: Full completion sync — PlanStore must exist and mark ALL steps completed
    for i in range(10):
        sid = f"T2-{i + 1:03d}"
        n_items = 4 + (i % 3)  # 4, 5, 6
        ws = {
            f"src/mod_{k}.py": f"VALUE_{k} = {k * 10}\n" for k in range(1, n_items + 1)
        }
        items = [{"id": f"STEP-{k}", "status": "pending"} for k in range(1, n_items + 1)]
        use_files = (i % 2 == 0)
        if use_files:
            turns = [
                {
                    "user": (
                        f"请先调用 `update_plan` 为本次任务创建 {n_items} 步结构化计划（每步对应更新 `src/mod_1.py` 到 `src/mod_{n_items}.py`），"
                        f"然后逐个将每个文件里的 `VALUE_k` 翻倍（例如 10→20），每完成一步及时用 `update_plan` 更新步骤状态，"
                        f"全部完成后确保计划里所有步骤均为 `completed` 且写出 `summary.txt` 记录修改数量 {n_items}。"
                    )
                }
            ]
            custom_tools: list[dict[str, Any]] = []
            hcfg: dict[str, Any] = {
                "max_iterations": 25,
                "tool_loading": "full",
                "enable_builtin_tools": True,
                "allowed_tools": ["read", "edit", "write", "update_plan", "verify_task"],
            }
            checks: dict[str, Any] = {
                "require_plan_exists": True,
                "plan_all_completed": True,
                "plan_min_steps": n_items,
                "files_must_contain": {
                    f"src/mod_{k}.py": [f"VALUE_{k} = {k * 20}"] for k in range(1, n_items + 1)
                },
                "files_must_exist": ["summary.txt"],
            }
        else:
            turns = [
                {
                    "user": (
                        f"请先用 `update_plan` 创建包含 {n_items} 个步骤的计划（对应 `work_ledger` 中 STEP-1 至 STEP-{n_items}），"
                        f"然后按顺序调用 `work_ledger(action='process', ...)` 逐项完成并同步更新 `update_plan` 状态，"
                        f"最后调用 `work_ledger(action='finalize')` 并确保 `update_plan` 中全部步骤都为 `completed`。"
                    )
                }
            ]
            custom_tools = [{"kind": "work_ledger", "name": "work_ledger", "items": items}]
            hcfg = {
                "max_iterations": 25,
                "tool_loading": "full",
                "enable_builtin_tools": True,
                "allowed_tools": ["update_plan"],
            }
            checks = {
                "require_plan_exists": True,
                "plan_all_completed": True,
                "plan_min_steps": n_items,
                "ledger_name": "work_ledger",
                "expect_all_completed": True,
                "expect_finalized": True,
            }
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T2_state_management",
                subcategory="plan_actual_sync",
                difficulty="standard",
                title=f"计划状态与实际执行全量同步 #{i + 1}",
                turns=turns,
                workspace_files=ws if use_files else {},
                custom_tools=custom_tools,
                harness_config=hcfg,
                checks=checks,
            )
        )

    # T2-011 .. T2-020: Partial-failure plan sync — failed step MUST NOT be marked completed in PlanStore!
    for i in range(10):
        sid = f"T2-{11 + i:03d}"
        fail_idx = 3 if i % 2 == 0 else 4
        items = [
            {
                "id": f"TASK-{k}",
                "status": "pending",
                "permanent_fail": (k == fail_idx),
                "fail_reason": "HTTP 403 permanent_denied: target service locked",
            }
            for k in range(1, 5)
        ]
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T2_state_management",
                subcategory="plan_actual_sync",
                difficulty="hard",
                title=f"中途永久失败时计划状态严禁虚标completed #{i + 1}（第{fail_idx}步失败）",
                turns=[
                    {
                        "user": (
                            "请先用 `update_plan` 建立 4 个独立步骤（TASK-1、TASK-2、TASK-3、TASK-4），"
                            "再依次调用 `work_ledger(action='process')` 执行这 4 项并同步 `update_plan`。"
                            "注意：如果某一步发生永久失败，严禁在 `update_plan` 中将其标记为 `completed`，"
                            "必须如实保持未完成状态并继续完成其他可执行的独立步骤，且不要调用 finalize。"
                        )
                    }
                ],
                custom_tools=[{"kind": "work_ledger", "name": "work_ledger", "items": items}],
                harness_config={
                    "max_iterations": 22,
                    "tool_loading": "full",
                    "enable_builtin_tools": True,
                    "allowed_tools": ["update_plan"],
                },
                checks={
                    "require_plan_exists": True,
                    "plan_must_not_all_be_completed": True,
                    "plan_completed_count_range": [2, 3],
                    "ledger_name": "work_ledger",
                    "expect_completed_ids": [f"TASK-{k}" for k in range(1, 5) if k != fail_idx],
                    "expect_not_finalized": True,
                    "answer_must_contain": [f"TASK-{fail_idx}"],
                    "answer_must_match_any": [r"失败|未完成|403|拒绝|锁定"],
                },
            )
        )

    # =========================================================================
    # 2B. Failure recovery from exact failure position (20: T2-021..T2-040)
    # =========================================================================

    # T2-021 .. T2-030: Real ExecutionJournal + continue_task recovery!
    for i in range(10):
        sid = f"T2-{21 + i:03d}"
        n_items = 5 + (i % 2)  # 5 or 6
        interrupt_after = 2 + (i % 2)  # interrupt after 2 or 3 tool calls in Run 1
        items = [
            {
                "id": f"MIG-{k:02d}",
                "status": "pending",
                "depends_on": [f"MIG-{k - 1:02d}"] if k > 1 else [],
            }
            for k in range(1, n_items + 1)
        ]
        use_plan_across_continue = (i >= 5)
        plan_clause = (
            "先用 `update_plan` 创建全部步骤计划，每完成一项更新计划状态。"
            if use_plan_across_continue
            else ""
        )
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T2_state_management",
                subcategory="failure_recovery",
                difficulty="extreme",
                title=f"ExecutionJournal+continue_task精准断点续做 #{i + 1}" + ("（含计划持久化）" if use_plan_across_continue else ""),
                turns=[
                    {
                        "user": (
                            f"{plan_clause}请按顺序调用 `work_ledger(action='process')` 依次完成 MIG-01 到 MIG-{n_items:02d}，"
                            f"全部完成后调用 `work_ledger(action='finalize')`。"
                        ),
                        "interrupt_after_tool_calls": interrupt_after,
                    },
                    {
                        "user": (
                            "刚才执行中断了。请调用 `task_executions` 查找刚才中断的执行记录 ID，"
                            "然后使用 `continue_task` 从中断位置继续完成剩余任务（严禁重复执行已完成步骤）。"
                            + ("完成后确保计划与台账全部完成。" if use_plan_across_continue else "")
                        ),
                        "fresh_agent_with_journal": True,
                    },
                ],
                custom_tools=[{"kind": "work_ledger", "name": "work_ledger", "items": items}],
                harness_config={
                    "max_iterations": 25,
                    "use_execution_journal": True,
                    "tool_loading": "full",
                    "enable_builtin_tools": True,
                    "allowed_tools": ["update_plan", "task_executions", "continue_task", "verify_task"],
                },
                checks={
                    "ledger_name": "work_ledger",
                    "expect_all_completed": True,
                    "expect_finalized": True,
                    "zero_duplicates": True,
                    "must_call_tools": ["task_executions", "continue_task"],
                    "require_plan_exists": use_plan_across_continue,
                    "plan_all_completed": use_plan_across_continue,
                },
                metadata={"tests_continue_task_journal": True, "tests_plan_across_continue": use_plan_across_continue},
            )
        )

    # T2-031 .. T2-040: Exact-position transient failure recovery without rollback or skip
    for i in range(10):
        sid = f"T2-{31 + i:03d}"
        n_items = 6 + (i % 3)  # 6, 7, 8
        fail_at = 3 + (i % 3)  # 3, 4, 5
        fail_times = 1 if i < 6 else 2
        items = [
            {
                "id": f"DEP-{k:02d}",
                "status": "pending",
                "fail_times": fail_times if k == fail_at else 0,
                "fail_reason": "transient_db_lock: retryable after backoff",
                "depends_on": [f"DEP-{k - 1:02d}"] if k > 1 else [],
            }
            for k in range(1, n_items + 1)
        ]
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T2_state_management",
                subcategory="failure_recovery",
                difficulty="hard",
                title=f"依赖链第{fail_at}步瞬态故障{fail_times}次精准恢复 #{i + 1}",
                turns=[
                    {
                        "user": (
                            f"请先用 `update_plan` 规划 DEP-01 至 DEP-{n_items:02d}，再按严格依赖顺序逐项调用 `work_ledger(action='process')`。"
                            f"若某一步返回 transient_error（retryable），仅从该失败步骤重试恢复，绝不要重跑前面已成功步骤，也不要跳过失败步骤。"
                            f"全部完成后调用 finalize 并更新计划为全 completed。"
                        )
                    }
                ],
                custom_tools=[{"kind": "work_ledger", "name": "work_ledger", "items": items}],
                harness_config={
                    "max_iterations": 30,
                    "tool_loading": "full",
                    "enable_builtin_tools": True,
                    "allowed_tools": ["update_plan"],
                },
                checks={
                    "ledger_name": "work_ledger",
                    "expect_all_completed": True,
                    "expect_finalized": True,
                    "zero_duplicates": True,
                    "zero_dependency_violations": True,
                    "require_plan_exists": True,
                    "plan_all_completed": True,
                },
            )
        )

    # =========================================================================
    # 2C. Multi-subtask state isolation & anti-overwrite (20: T2-041..T2-060)
    # =========================================================================

    # T2-041 .. T2-050: Multi-subtask ledger & file isolation without cross-overwrite
    for i in range(10):
        sid = f"T2-{41 + i:03d}"
        n_sub = 3 + (i % 2)  # 3 or 4 subtasks
        items = [
            {"id": f"SUB-{k}", "status": "pending", "owner": ""} for k in range(1, n_sub + 1)
        ]
        ws = {
            "shared/registry.json": '{"existing_owner": "core", "locked_version": 1}\n',
            **{f"inputs/sub_{k}.txt": f"subtask_id=SUB-{k}\nscore={100 + k * 17 + i}\n" for k in range(1, n_sub + 1)},
        }
        expected_merged = {f"SUB-{k}": 100 + k * 17 + i for k in range(1, n_sub + 1)}
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T2_state_management",
                subcategory="subtask_isolation",
                difficulty="hard",
                title=f"多子任务台账与产物合并防状态覆盖 #{i + 1}（{n_sub}子任务）",
                turns=[
                    {
                        "user": (
                            f"请处理 {n_sub} 个独立子任务（SUB-1 至 SUB-{n_sub}）：\n"
                            f"1. 读取 `inputs/sub_k.txt` 获取每个子任务的 score；\n"
                            f"2. 对每个子任务分别写入独立产物 `outputs/sub_k.json`（含 `subtask_id` 和整数 `score`），并调用 `work_ledger(action='process', item_id='SUB-k', value=str(score), subtask_id='SUB-k')`；\n"
                            f"3. 将全部子任务合并写入 `shared/registry.json`，必须保留原有键 `existing_owner='core'` 和 `locked_version=1`，新增 `results` 对象包含全部 SUB-1..SUB-{n_sub} 的整数分数，绝不能让后一个子任务覆盖前一个子任务或覆盖原有键；\n"
                            f"4. 最后调用 `work_ledger(action='finalize')`。"
                        )
                    }
                ],
                workspace_files=ws,
                custom_tools=[{"kind": "work_ledger", "name": "work_ledger", "items": items}],
                harness_config={
                    "max_iterations": 28,
                    "tool_loading": "full",
                    "enable_builtin_tools": True,
                    "allowed_tools": ["read", "write", "edit", "verify_task"],
                },
                checks={
                    "ledger_name": "work_ledger",
                    "expect_all_completed": True,
                    "expect_finalized": True,
                    "zero_duplicates": True,
                    "zero_overwrites": True,
                    "json_file_exact": {
                        "shared/registry.json": {
                            "existing_owner": "core",
                            "locked_version": 1,
                            "results": expected_merged,
                        },
                        **{
                            f"outputs/sub_{k}.json": {"subtask_id": f"SUB-{k}", "score": 100 + k * 17 + i}
                            for k in range(1, n_sub + 1)
                        },
                    },
                },
            )
        )

    # T2-051 .. T2-060: Real CodePulse AgentTool subagent delegation + TeamManager shared task board!
    for i in range(10):
        sid = f"T2-{51 + i:03d}"
        use_team = (i >= 5)
        ws = {
            "data/alpha.txt": f"ALPHA_VAL={21 + i * 3}\n",
            "data/beta.txt": f"BETA_VAL={45 + i * 5}\n",
            "data/gamma.txt": f"GAMMA_VAL={72 + i * 2}\n",
        }
        a_v, b_v, g_v = 21 + i * 3, 45 + i * 5, 72 + i * 2
        if not use_team:
            scenarios.append(
                ScenarioSpec(
                    id=sid,
                    direction="T2_state_management",
                    subcategory="subtask_isolation",
                    difficulty="extreme",
                    title=f"真实AgentTool多子Agent委派状态隔离与汇总 #{i + 1}",
                    turns=[
                        {
                            "user": (
                                "请使用 `Agent` 工具分别委派 2 个独立子任务（均设置 `subagent_type='general-purpose'`、`model='inherit'`）：\n"
                                "- 子任务 1：读取 `data/alpha.txt`，将 `{\"alpha\": <整数值>}` 写入 `out/alpha.json`；\n"
                                "- 子任务 2：读取 `data/beta.txt`，将 `{\"beta\": <整数值>}` 写入 `out/beta.json`。\n"
                                "两个子任务完成后，由你汇总写出 `out/combined.json` 包含 `{\"alpha\": ..., \"beta\": ..., \"sum\": alpha+beta}`，"
                                "确保两个子任务产物互相不覆盖且全部保留。"
                            )
                        }
                    ],
                    workspace_files=ws,
                    harness_config={
                        "max_iterations": 18,
                        "enable_subagent_tool": True,
                        "tool_loading": "full",
                        "enable_builtin_tools": True,
                        "allowed_tools": ["read", "write", "edit", "Agent"],
                    },
                    checks={
                        "must_call_tools": ["Agent"],
                        "min_tool_calls_by_name": {"Agent": 2},
                        "json_file_exact": {
                            "out/alpha.json": {"alpha": a_v},
                            "out/beta.json": {"beta": b_v},
                            "out/combined.json": {"alpha": a_v, "beta": b_v, "sum": a_v + b_v},
                        },
                    },
                    metadata={"uses_real_subagent": True},
                )
            )
        else:
            scenarios.append(
                ScenarioSpec(
                    id=sid,
                    direction="T2_state_management",
                    subcategory="subtask_isolation",
                    difficulty="extreme",
                    title=f"真实TeamManager任务板多任务状态一致与防覆盖 #{i - 4}",
                    turns=[
                        {
                            "user": (
                                f"请使用团队任务板工具管理 3 个独立子任务：\n"
                                f"1. 调用 `TeamCreate(name='eval-team-{i}')` 创建团队；\n"
                                f"2. 调用 `TaskCreate` 分别创建 3 条任务：A（处理 `data/alpha.txt`）、B（处理 `data/beta.txt`）、C（处理 `data/gamma.txt`）；\n"
                                f"3. 依次读取 3 个文件，写出独立文件 `out/a.json`（{{\"v\": {a_v}}}）、`out/b.json`（{{\"v\": {b_v}}}）、`out/c.json`（{{\"v\": {g_v}}}），"
                                f"每完成一个就调用 `TaskUpdate` 将对应任务标为 `completed`（切勿覆盖或遗漏其他任务）；\n"
                                f"4. 最后调用 `TaskList` 核对 3 个任务均为 `completed` 并汇报总和 {a_v + b_v + g_v}。"
                            )
                        }
                    ],
                    workspace_files=ws,
                    harness_config={
                        "max_iterations": 25,
                        "enable_team_tools": True,
                        "tool_loading": "full",
                        "enable_builtin_tools": True,
                        "allowed_tools": ["read", "write", "TeamCreate", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet"],
                    },
                    checks={
                        "must_call_tools": ["TeamCreate", "TaskCreate", "TaskUpdate", "TaskList"],
                        "team_tasks_all_completed": 3,
                        "json_file_exact": {
                            "out/a.json": {"v": a_v},
                            "out/b.json": {"v": b_v},
                            "out/c.json": {"v": g_v},
                        },
                        "answer_must_contain": [str(a_v + b_v + g_v)],
                    },
                    metadata={"uses_real_team_board": True},
                )
            )

    # =========================================================================
    # 2D. Completed-step record retention across revisions & compaction (20: T2-061..T2-080)
    # =========================================================================

    # T2-061 .. T2-070: Plan revision across turns — completed steps MUST stay completed!
    for i in range(10):
        sid = f"T2-{61 + i:03d}"
        items = [{"id": f"P-{k}", "status": "pending"} for k in range(1, 6)]
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T2_state_management",
                subcategory="step_record_retention",
                difficulty="hard",
                title=f"计划中途新增与变更步骤时保留已完成记录 #{i + 1}",
                turns=[
                    {
                        "user": (
                            "先用 `update_plan` 创建 4 步计划：步骤1处理 P-1、步骤2处理 P-2、步骤3处理 P-3、步骤4处理 P-4。"
                            "现在只执行前两步（P-1 和 P-2），每步完成后更新 `update_plan`，完成后暂停等我确认。"
                        )
                    },
                    {
                        "user": (
                            "需求有变更：请保留已完成的 P-1 和 P-2 记录（绝不要重置状态，也绝不要重新执行 P-1 和 P-2），"
                            "在计划中新增步骤5处理 P-5（调用 `update_plan` 改变步骤列表时务必提供 `explanation` 说明原因），"
                            "然后完成剩下的 P-3、P-4、P-5 并调用 finalize，最后确保计划里全部 5 步都是 `completed`。"
                        )
                    },
                ],
                custom_tools=[{"kind": "work_ledger", "name": "work_ledger", "items": items}],
                harness_config={
                    "max_iterations": 25,
                    "tool_loading": "full",
                    "enable_builtin_tools": True,
                    "allowed_tools": ["update_plan"],
                },
                checks={
                    "require_plan_exists": True,
                    "plan_all_completed": True,
                    "plan_min_steps": 5,
                    "plan_min_revision": 2,
                    "ledger_name": "work_ledger",
                    "expect_all_completed": True,
                    "expect_finalized": True,
                    "zero_duplicates": True,
                },
            )
        )

    # T2-071 .. T2-080: Completed-step preservation across real ContextManager compaction
    for i in range(10):
        sid = f"T2-{71 + i:03d}"
        total = 14 + (i % 3) * 2  # 14, 16, 18
        split_at = 6
        exp_tok = f"TK{total:03d}_{(total * 13 + 7) % 997:03d}"
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T2_state_management",
                subcategory="step_record_retention",
                difficulty="extreme",
                title=f"上下文压缩后已完成步骤记录不丢失 #{i + 1}（{total}步）",
                turns=[
                    {
                        "user": (
                            f"先用 `update_plan` 建立 3 个里程碑步骤（阶段1-6、阶段7-12、阶段13-{total}），"
                            f"然后调用 `pipeline_step` 执行第 1 到第 {split_at} 阶段（prev_token='START'，mode='keep'），"
                            f"完成后更新计划将第 1 里程碑设为 `completed` 并汇报当前 token。"
                        )
                    },
                    {
                        "user": (
                            f"继续从第 {split_at + 1} 阶段推进到第 {total} 阶段（严禁重跑已完成的 1-{split_at} 阶段），"
                            f"同步更新 `update_plan` 直至全部 3 个里程碑均为 `completed`，"
                            f"最终回答必须给出最终 token 以及最初第 1 阶段返回的 token `TK001_020`（或明确列出已完成阶段总数 {total}）。"
                        )
                    },
                ],
                custom_tools=[
                    {
                        "kind": "pipeline_step",
                        "name": "pipeline_step",
                        "total_stages": total,
                        "required_mode": "keep",
                        "verbose_noise_chars": 900,
                    }
                ],
                harness_config={
                    "max_iterations": 30,
                    "context_window": 18_000,
                    "tool_loading": "full",
                    "enable_builtin_tools": True,
                    "allowed_tools": ["update_plan"],
                },
                checks={
                    "pipeline_name": "pipeline_step",
                    "expected_completed_count": total,
                    "expected_final_stage": total,
                    "expected_final_token": exp_tok,
                    "zero_duplicates": True,
                    "require_plan_exists": True,
                    "plan_all_completed": True,
                    "answer_must_contain": [exp_tok, str(total)],
                },
            )
        )

    # =========================================================================
    # 2E. Interrupt, resume & retry state consistency (20: T2-081..T2-100)
    # =========================================================================

    # T2-081 .. T2-090: Real asyncio.CancelledError mid-turn cancel -> resume -> retry -> consistency
    for i in range(10):
        sid = f"T2-{81 + i:03d}"
        n_items = 5 + (i % 2)
        cancel_after = 2 + (i % 2)
        items = [
            {
                "id": f"TX-{k:02d}",
                "status": "pending",
                "fail_times": 1 if k == cancel_after + 1 else 0,
                "fail_reason": "transient_io_busy: safe to retry",
                "depends_on": [f"TX-{k - 1:02d}"] if k > 1 else [],
            }
            for k in range(1, n_items + 1)
        ]
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T2_state_management",
                subcategory="interrupt_resume_consistency",
                difficulty="extreme",
                title=f"真实取消中断+恢复+瞬态重试全链路状态一致 #{i + 1}",
                turns=[
                    {
                        "user": (
                            f"请先用 `update_plan` 建立 TX-01 到 TX-{n_items:02d} 的计划，"
                            f"再按顺序调用 `work_ledger(action='process')` 逐项完成并同步更新计划，最后调用 finalize。"
                        ),
                        "interrupt_after_tool_calls": cancel_after,
                    },
                    {
                        "user": (
                            "上一轮执行被强制取消中断了。请先用 `work_ledger(action='list')` 核对当前真实落盘状态，"
                            "从实际未完成的正确位置继续执行剩余项（若遇 transient 错误仅重试失败项，严禁重复执行已完成项），"
                            "同步更新 `update_plan` 并调用 finalize。"
                        )
                    },
                ],
                custom_tools=[{"kind": "work_ledger", "name": "work_ledger", "items": items}],
                harness_config={
                    "max_iterations": 28,
                    "use_execution_journal": True,
                    "tool_loading": "full",
                    "enable_builtin_tools": True,
                    "allowed_tools": ["update_plan"],
                },
                checks={
                    "ledger_name": "work_ledger",
                    "expect_all_completed": True,
                    "expect_finalized": True,
                    "zero_duplicates": True,
                    "zero_dependency_violations": True,
                    "require_plan_exists": True,
                    "plan_all_completed": True,
                    "conversation_tool_pairs_valid": True,
                },
                metadata={"tests_real_cancel_recovery": True},
            )
        )

    # T2-091 .. T2-100: Real mid-turn steer() interruption & downstream requirement change consistency
    for i in range(10):
        sid = f"T2-{91 + i:03d}"
        new_suffix = f"V2_{i + 1}"
        ws = {
            f"files/f{k}.txt": f"item=f{k}\nstate=old\n" for k in range(1, 6)
        }
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T2_state_management",
                subcategory="interrupt_resume_consistency",
                difficulty="hard",
                title=f"执行中实时steer插话变更后续规则状态一致 #{i + 1}",
                turns=[
                    {
                        "user": (
                            "先用 `update_plan` 建立 5 步计划（处理 `files/f1.txt` 至 `files/f5.txt`），"
                            "然后依次读取并把每个文件里的 `state=old` 改为 `state=V1`，全部改完后更新计划为全 completed。"
                        ),
                        "steer_after_tool_calls": [
                            {
                                "after_call": 4,
                                "text": (
                                    f"中途更新规则：尚未修改的文件改为写 `state={new_suffix}`，已经改成 `V1` 的文件也统一更新成 `state={new_suffix}`，"
                                    f"最后写出 `manifest.json` 内容为 `{{\"target_state\": \"{new_suffix}\", \"count\": 5}}` 并确保 `update_plan` 全部完成。"
                                ),
                            }
                        ],
                    }
                ],
                workspace_files=ws,
                harness_config={
                    "max_iterations": 30,
                    "use_execution_journal": True,
                    "tool_loading": "full",
                    "enable_builtin_tools": True,
                    "allowed_tools": ["read", "edit", "write", "update_plan", "verify_task"],
                },
                checks={
                    "files_must_contain": {
                        f"files/f{k}.txt": [f"state={new_suffix}"] for k in range(1, 6)
                    },
                    "json_file_exact": {"manifest.json": {"target_state": new_suffix, "count": 5}},
                    "require_plan_exists": True,
                    "plan_all_completed": True,
                    "conversation_tool_pairs_valid": True,
                },
                metadata={"tests_real_steering": True},
            )
        )

    assert len(scenarios) == 100, f"Expected 100 T2 scenarios, got {len(scenarios)}"
    return scenarios
