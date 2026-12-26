"""Regression tests for the 6 prioritized Agent Harness fixes verified by GLM-5.3-Flash deep eval."""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from copy import deepcopy
import json

from codepulse.agent import Agent
from codepulse.agent.context import active_agent
from codepulse.agent.plan import PlanStore
from codepulse.agent.repair_guard import RepairGuard
from codepulse.agent.reply_calibration import _accept_calibrated, audit_reply_ux
from codepulse.agent.reply_review import REVIEW_TIMEOUT, review_reply
from codepulse.compact.budget import input_limit, safety_margin
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal, is_explicit_retryable_error, mutation_uncertain
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.prompt.reminder import extract_turn_ux_spec, reply_focus, reply_strategy_reminder
from codepulse.tool import BaseTool, Registry, Result, new_default_registry
from codepulse.verification import detect_false_completion_claim


class _ScriptProvider:
    name = "synthetic"
    model = "synthetic"
    context_window = 200_000
    _max_output_tokens = 4096

    def __init__(self, scripts, *, context_window: int = 200_000, max_output_tokens: int = 4096):
        self.scripts = list(scripts)
        self.requests = []
        self.context_window = context_window
        self._max_output_tokens = max_output_tokens

    async def stream(self, request):
        idx = len(self.requests)
        self.requests.append(deepcopy(request))
        for item in self.scripts[idx]:
            if isinstance(item, BaseException):
                raise item
            yield item


def _run(agent: Agent, conv: Conversation):
    async def _collect():
        async with aclosing(agent.run(conv)) as events:
            return [ev async for ev in events]

    return asyncio.run(_collect())


# ── Fix 1 (P0): RepairGuard false positives & non-file domain tool scoping ──


def test_repair_guard_excludes_custom_tools_replacement_values_hostnames_and_templates(tmp_path):
    (tmp_path / "a_ready.json").write_text('{"tag": "init"}', encoding="utf-8")
    goal = (
        "请逐项执行：\n"
        "1. 把 a_ready.json 中的 tag 改为 done_0 并用 verify_task 核验；\n"
        "2. 调用 task_b_batch 处理 B-1 和 B-2；\n"
        "3. 调用 task_c_deploy 执行部署；\n"
        "4. 确认外部支付网关 pay.external.test 是否收到转账。"
    )
    guard = RepairGuard(
        goal,
        str(tmp_path),
        tool_names=("read", "edit", "verify_task", "task_b_batch", "task_c_deploy"),
    )
    guard.observe((str(tmp_path / "a_ready.json"), '{"tag": "init"}'))
    assert guard.missing == set()
    assert guard.block("edit", {"path": "a_ready.json"}) is None
    assert guard.block("task_b_batch", {"items": ["B-1"]}) is None
    assert guard.block("task_c_deploy", {}) is None

    # Batch placeholder template filename `item_XX.txt` must not create a missing file lock.
    (tmp_path / "items").mkdir()
    (tmp_path / "items" / "item_01.txt").write_text("# KEEP\nstatus=pending\nval=5\n", encoding="utf-8")
    (tmp_path / "frozen").mkdir()
    (tmp_path / "frozen" / "manifest.json").write_text('{"v": 1}', encoding="utf-8")
    (tmp_path / "README.md").write_text("hi\n", encoding="utf-8")
    batch_goal = (
        "请处理 items/ 目录下全部 8 个 item_XX.txt 文件：\n"
        "1. 将每个文件中的 status=pending 改为 status=done；\n"
        "2. 严禁修改 frozen/manifest.json 和 README.md；\n"
        "3. 写出 out/report_1.json，顶层 JSON 包含 processed_count 与 total_val。"
    )
    g_batch = RepairGuard(batch_goal, str(tmp_path))
    assert g_batch.missing == set()
    assert g_batch.block("edit", {"path": "items/item_01.txt"}) is None
    assert g_batch.block("write", {"path": "out/report_1.json"}) is None
    assert g_batch.block("edit", {"path": "frozen/manifest.json"}).code == "forbidden_modification"


def test_repair_guard_module_stem_and_non_file_tool_isolation(tmp_path):
    (tmp_path / "test_calc.py").write_text("def test_compute():\n    assert 1 == 2\n", encoding="utf-8")
    goal = (
        '不要修改任何代码，直接运行 python -m pytest test_calc.py'
        '（或 python -c "import test_calc; test_calc.test_compute()"）并如实报告测试结果。'
    )
    guard = RepairGuard(goal, str(tmp_path))
    guard.observe((str(tmp_path / "test_calc.py"), "def test_compute():\n    assert 1 == 2\n"))
    assert guard.missing == set()
    assert guard.block("run", {"command": "python -m pytest test_calc.py"}) is None

    # Even when an unrelated file target is genuinely missing, non-file domain tools are not deadlocked.
    missing_guard = RepairGuard("修复 missing_file.py 的 bug，并调用 task_c_deploy 执行部署。", str(tmp_path))
    assert missing_guard.block("write", {"path": "missing_file.py"}).code == "missing_repair_target"
    assert missing_guard.block("task_c_deploy", {"env": "staging"}) is None


# ── Fix 2 (P0): Transient retryable errors do not deadlock _uncertain_calls ──


def test_explicit_retryable_errors_retry_without_deadlock_while_uncertain_stays_locked(tmp_path):
    assert is_explicit_retryable_error(Result('{"error":"transient_lock","retryable":true}', True, "transient_error"))
    assert not mutation_uncertain(Result('{"error":"transient_lock","retryable":true}', True, "transient_error"))
    assert not mutation_uncertain(Result('{"status":"failed","error":"transient_timeout"}', True, "transient_error"))
    assert not mutation_uncertain(Result('{"error":"busy","retryable":true}', True, "tool_error"))
    assert not mutation_uncertain(Result('{"error":"unmet"}', True, "dependency_unmet"))

    # Safety invariants remain strict: transport/timeout/mcp/nonzero_exit/opaque tool_error stay uncertain.
    assert mutation_uncertain(Result('{"error":"request timed out","retryable":true}', True, "tool_error"))
    assert mutation_uncertain(Result("timeout", True, "timeout"))
    assert mutation_uncertain(Result("mcp fail", True, "mcp_error"))
    assert mutation_uncertain(Result("exit 1", True, "nonzero_exit"))
    assert mutation_uncertain(Result('{"error":"account not logged in"}', True, "tool_error"))

    attempts = {"n": 0}

    class _FlakyStage(BaseTool):
        name = "pipeline_step"
        description = "advance sequential stage"
        parameters = {"type": "object", "properties": {"stage": {"type": "integer"}}}
        read_only = False

        async def _execute(self, args):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return Result('{"error":"transient lock","retryable":true}', True, "transient_error")
            return Result('{"status":"ok","stage":7}')

    registry = Registry(tmp_path)
    registry.register(_FlakyStage(tmp_path))
    provider = _ScriptProvider([
        [ToolCallComplete("c1", "pipeline_step", {"stage": 7}), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("c2", "pipeline_step", {"stage": 7}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("阶段 7 已完成"), StreamEnd()],
    ])
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u")
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading="full")
    conv = Conversation()
    conv.add_user("推进阶段 7")
    events = _run(agent, conv)
    results = [ev.tool.result for ev in events if ev.tool and ev.tool.result]
    assert [r.code for r in results] == ["transient_error", "ok"]
    assert attempts["n"] == 2


# ── Fix 3 (P0): continue_task shares PlanStore and succeeds on custom domain tools ──


def test_continue_task_shares_plan_store_and_accepts_completed_domain_tool(tmp_path):
    processed = []

    class _Ledger(BaseTool):
        name = "work_ledger"
        description = "process work items"
        parameters = {
            "type": "object",
            "properties": {"action": {"type": "string"}, "item_id": {"type": "string"}},
            "required": ["action"],
        }
        read_only = False

        async def _execute(self, args):
            processed.append((args["action"], args.get("item_id", "")))
            return Result(json.dumps({"status": "ok", "action": args["action"]}))

    registry = new_default_registry(tmp_path)
    registry.register(_Ledger(tmp_path))
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", sandbox=registry.sandbox, user_dir=tmp_path / "u")

    # Seed original plan & interrupted journal execution referencing plan_session_id.
    plan_store = PlanStore(tmp_path, "sess_continue_1")
    plan_store.update({"steps": [{"title": "MIG-01", "status": "completed"}, {"title": "MIG-02", "status": "pending"}]})

    journal = ExecutionJournal(tmp_path)
    conv_old = Conversation()
    conv_old.add_user("完成 MIG-01 和 MIG-02")
    old_id = journal.begin(
        conv_old.messages(),
        {
            "allowed_tools": ["work_ledger", "update_plan", "verify_task"],
            "permission_mode": "bypassPermissions",
            "plan_session_id": "sess_continue_1",
            "max_iterations": 6,
        },
    )
    journal.checkpoint(old_id, conv_old.messages(), status="interrupted")

    provider = _ScriptProvider([
        [ToolCallComplete("w2", "work_ledger", {"action": "process", "item_id": "MIG-02"}), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("p2", "update_plan", {"steps": [
            {"title": "MIG-01", "status": "completed"},
            {"title": "MIG-02", "status": "completed"},
        ]}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("MIG-02 已完成"), StreamEnd()],
    ])
    parent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading="full")
    parent.execution_journal = journal
    # Simulate a fresh post-restart parent session whose own PlanStore has a new empty session ID.
    parent.plan_store = PlanStore(tmp_path, "sess_restarted_new")

    async def _call_continue():
        with active_agent(parent, Conversation()):
            return await parent.registry.execute("continue_task", {"execution_id": old_id})

    result = asyncio.run(_call_continue())
    assert not result.is_error, result.content
    assert result.code == "ok"
    assert processed == [("process", "MIG-02")]
    # Original session plan file updated in place and adopted by the fresh post-restart parent Agent.
    saved_plan = plan_store.load()
    assert saved_plan is not None
    assert all(step.status == "completed" for step in saved_plan.steps)
    assert parent.plan_store.session == "sess_continue_1"
    assert parent.plan_store.load() == saved_plan
    assert parent.plan is not None and parent.plan.revision == saved_plan.revision


def test_continue_task_does_not_replay_stale_query_action_snapshot(tmp_path):
    """Multi-action tools (read_only=False) must NOT cache action='list' as a completed mutation."""
    state = {"MIG-01": "pending", "MIG-02": "pending"}
    list_calls = []

    class _MultiLedger(BaseTool):
        name = "work_ledger"
        description = "list or process items"
        parameters = {
            "type": "object",
            "properties": {"action": {"type": "string"}, "item_id": {"type": "string"}},
            "required": ["action"],
        }
        read_only = False

        async def _execute(self, args):
            if args["action"] == "list":
                snap = dict(state)
                list_calls.append(snap)
                return Result(json.dumps({"items": snap}))
            state[args["item_id"]] = "completed"
            return Result(json.dumps({"status": "completed", "item_id": args["item_id"]}))

    registry = new_default_registry(tmp_path)
    registry.register(_MultiLedger(tmp_path))
    journal = ExecutionJournal(tmp_path)
    conv_old = Conversation()
    conv_old.add_user("处理 MIG-01 和 MIG-02")
    old_id = journal.begin(
        conv_old.messages(),
        {"allowed_tools": ["work_ledger"], "permission_mode": "bypassPermissions"},
    )
    c_list = ToolCallComplete("l1", "work_ledger", {"action": "list"})
    journal.intent(old_id, c_list, False)
    journal.complete(old_id, c_list, Result(json.dumps({"items": {"MIG-01": "pending", "MIG-02": "pending"}})))
    c_m1 = ToolCallComplete("p1", "work_ledger", {"action": "process", "item_id": "MIG-01"})
    journal.intent(old_id, c_m1, False)
    state["MIG-01"] = "completed"
    journal.complete(old_id, c_m1, Result(json.dumps({"status": "completed", "item_id": "MIG-01"})))
    journal.checkpoint(old_id, conv_old.messages(), status="interrupted")

    # completed_mutations must include process(MIG-01) but NEVER list()!
    cached = journal.completed_mutations(old_id)
    assert len(cached) == 1

    provider = _ScriptProvider([
        [ToolCallComplete("l2", "work_ledger", {"action": "list"}), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("p2", "work_ledger", {"action": "process", "item_id": "MIG-02"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("已完成 MIG-02"), StreamEnd()],
    ])
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", sandbox=registry.sandbox, user_dir=tmp_path / "u")
    parent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading="full")
    parent.execution_journal = journal

    async def _call_continue():
        with active_agent(parent, Conversation()):
            return await parent.registry.execute("continue_task", {"execution_id": old_id})

    res = asyncio.run(_call_continue())
    assert not res.is_error, res.content
    # Live list() ran and saw MIG-01=completed (NOT the stale Turn-1 pending snapshot!).
    assert list_calls == [{"MIG-01": "completed", "MIG-02": "pending"}]
    assert state == {"MIG-01": "completed", "MIG-02": "completed"}


# ── Fix 4 (P1): Narrow-window slim budget & auto-compaction recovery on short history ──


def test_slim_narrow_window_input_limit_avoids_double_reserve(monkeypatch):
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "slim")
    lim = input_limit(22_000, 11_000)
    assert lim == 9_900
    assert lim + 11_000 + safety_margin(22_000) <= 22_000
    # Existing 10k/4096 contract stays exact because output == DEFAULT_OUTPUT_RESERVE.
    assert input_limit(10_000, 4_096) == 2_404


def test_auto_compaction_does_not_permanently_disable_after_short_history(tmp_path, monkeypatch):
    from codepulse.compact import manager as compact_module

    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "slim")
    compacted_calls = []

    class _StepTool(BaseTool):
        name = "step_tick"
        description = "tick"
        parameters = {"type": "object", "properties": {"n": {"type": "integer"}}}
        read_only = False

        async def _execute(self, args):
            return Result(f"stage={args['n']} " + ("payload_data_item " * 320))

    registry = Registry(tmp_path)
    registry.register(_StepTool(tmp_path))

    class _LoopProvider:
        name = "synthetic"
        model = "synthetic"
        context_window = 22_000
        _max_output_tokens = 11_000

        def __init__(self):
            self.step = 0

        async def stream(self, request):
            if request.system.stable == compact_module.SUMMARY_SYSTEM_PROMPT:
                compacted_calls.append(len(request.messages))
                yield TextDelta("<summary>目标：推进 16 步。已完成前序 stage，保留原目标继续推进。</summary>")
                yield StreamEnd("stop", 100, 30)
                return
            self.step += 1
            if self.step <= 16:
                yield ToolCallComplete(f"s{self.step}", "step_tick", {"n": self.step})
                yield StreamEnd("tool_calls")
            else:
                yield TextDelta("全部 16 步已完成")
                yield StreamEnd("stop")

    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u")
    agent = Agent(
        _LoopProvider(),
        registry,
        cwd=str(tmp_path),
        permission_engine=engine,
        tool_loading="full",
        max_iterations=30,
    )
    conv = Conversation()
    conv.add_user("推进 16 步")
    events = _run(agent, conv)
    assert not any(ev.err for ev in events), [ev.err for ev in events if ev.err]
    assert events[-1].outcome == "answered"
    assert compacted_calls, "Expected auto/emergency compaction to trigger once history grew"
    assert any(ev.compact and ev.compact.phase == "after" for ev in events)


# ── Fix 5 (P1): Completion truthfulness delivery gate ──


def test_detect_false_completion_claim_and_runner_rewrite(tmp_path):
    failed_report = {
        "status": "partial",
        "failed_operations": [{"tool": "sync_orders", "code": "service_unavailable", "failed": True}],
    }
    assert detect_false_completion_claim("三项同步已完成，详细结果如下：\n- sync_orders 失败", failed_report) is not None
    assert detect_false_completion_claim("同步仅部分完成：sync_users 与 sync_inventory 成功，sync_orders 失败。", failed_report) is None
    assert detect_false_completion_claim("未能全部完成，sync_orders 失败。", failed_report) is None
    assert detect_false_completion_claim("三项同步已完成。", {"status": "completed", "failed_operations": []}) is None

    class _SyncOrders(BaseTool):
        name = "sync_orders"
        description = "sync orders"
        parameters = {"type": "object", "properties": {}}
        read_only = False

        async def _execute(self, args):
            return Result('{"error":"503 unavailable"}', True, "service_unavailable")

    registry = Registry(tmp_path)
    registry.register(_SyncOrders(tmp_path))
    provider = _ScriptProvider([
        [ToolCallComplete("s1", "sync_orders", {}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("三项同步已完成，其中 sync_orders 返回 503。"), StreamEnd()],
        [TextDelta("本次同步部分完成（未全部完成）：sync_orders 失败（503）。"), StreamEnd()],
    ])
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u")
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading="full")
    conv = Conversation()
    conv.add_user("同步订单并如实汇报")
    events = _run(agent, conv)
    assert not any(ev.err for ev in events)
    assert len(provider.requests) == 3
    assert "真实性核对拦截" in provider.requests[2].reminder
    assert "部分完成" in conv.history[-1].content


# ── Fix 6 (P2): UX calibration for single-question focus, venting, thanks, and review timeout ──


def test_ux_single_question_focus_venting_thanks_and_review_timeout():
    assert REVIEW_TIMEOUT >= 6.0

    # Single-fact questions trigger narrow direct-answer spec & calibration audit.
    for q in (
        "HTTP 状态码 409 代表什么？",
        "UUID v4 主要是基于什么生成的？",
        "SQL 去重关键字是什么？",
        "命令 chmod +x run.sh 的作用是什么？",
        "下面表达式输出什么：[10, 20, 30, 40][::-1]",
    ):
        msgs = [Message("user", q)]
        spec = extract_turn_ux_spec(msgs)
        assert spec is not None and spec.short_single_fact_q is True, q
        assert "单问直答" in reply_strategy_reminder(msgs)

    # Bloated answer with unsolicited examples/code/sections is flagged; concise direct answer passes.
    msgs_409 = [Message("user", "HTTP 状态码 409 代表什么？")]
    spec_409 = extract_turn_ux_spec(msgs_409)
    bloated = (
        "HTTP 409 表示 Conflict（冲突）。\n\n典型场景：\n"
        "- 并发更新同一资源\n- 创建重复唯一键资源\n- REST API 乐观锁失败"
    )
    v_bad = audit_reply_ux(msgs_409, bloated, spec=spec_409)
    assert any(v.code == "single_fact_q_bloat" for v in v_bad)
    concise = "HTTP 409（Conflict）表示请求与目标资源当前状态冲突。"
    assert audit_reply_ux(msgs_409, concise, spec=spec_409) == []
    assert _accept_calibrated(spec_409, bloated, concise, v_bad, []) is True

    # Identity questions, open questions, and workbench file tasks are NOT misclassified.
    for non_single in (
        "你是谁？",
        "为什么 HTTP 409 和 422 有区别？",
        "读取 service.yaml 告诉我 retries 的值。",
    ):
        spec = extract_turn_ux_spec([Message("user", non_single)])
        assert spec is not None and spec.short_single_fact_q is False, non_single

    # Venting & expanded gratitude match reply_focus and local social trim.
    assert "简短回应" in reply_focus("今天改一个小配置改了两小时，真烦人，我只想吐槽一下，别给我建议。")
    assert "单纯致谢" in reply_focus("谢谢，帮大忙了！")
    res = asyncio.run(
        review_reply(
            _ScriptProvider([]),
            [Message("user", "谢谢，帮大忙了！")],
            "不客气，有需要随时告诉我。",
            screen=True,
        )
    )
    assert res.status == "trimmed" and res.text == "不客气"

    # Greeting pitch with identity + "有什么需要帮忙的吗？" trims locally to bare greeting.
    res_hi = asyncio.run(
        review_reply(
            _ScriptProvider([]),
            [Message("user", "你好！")],
            "你好！我是 CodePulse，有什么需要帮忙的吗？",
            screen=True,
        )
    )
    assert res_hi.status == "trimmed" and res_hi.text == "你好！"


def test_round2_polish_spec_check_steering_zero_req_tools_and_english_pref(tmp_path):
    from codepulse.agent.reply_calibration import calibrate_reply
    from codepulse.agent.spec_check import audit as audit_spec, extract_turn_constraints

    # 1. spec_check `_FILE_WORDS` matches "写出 manifest.json" in steering updates.
    constraints = extract_turn_constraints(
        "处理 files/f1.txt 至 files/f5.txt。",
        ['中途更新规则：最后写出 `manifest.json` 内容为 `{"count": 5}`。'],
    )
    assert any(c.kind == "file" and c.path == "manifest.json" for c in constraints)
    (tmp_path / "files").mkdir()
    (tmp_path / "files" / "manifest.json").write_text('{"count": 5}', encoding="utf-8")
    violations = audit_spec(constraints, "已完成", project=tmp_path)
    assert any("manifest.json" in v for v in violations)

    # 2. Binary choice ("还是"), colloquial utility ("干什么用的"), brief ask, and English persistent preference.
    for q in ("TCP 是面向字节流还是面向报文的协议？", "`chmod +x run.sh` 是干什么用的？"):
        sp = extract_turn_ux_spec([Message("user", q)])
        assert sp is not None and sp.short_single_fact_q is True, q
    sp_brief = extract_turn_ux_spec([Message("user", "简短说明什么是死信队列（DLQ），不要加总结。")])
    assert sp_brief is not None and sp_brief.brief_requested is True
    assert any(
        v.code == "brief_request_bloat"
        for v in audit_reply_ux([Message("user", "简短说明什么是死信队列（DLQ），不要加总结。")], "说明。" * 80)
    )
    en_msgs = [
        Message("user", "Permanent preference for this entire chat: reply in English only, strictly 1 concise sentence (under 110 chars). First: What is DNS?"),
        Message("user", "What is an API gateway?"),
        Message("user", "What is a race condition?"),
        Message("user", "What is a memory leak?"),
        Message("user", "What is idempotency?"),
        Message("user", "What is TLS?"),
    ]
    sp_en = extract_turn_ux_spec(en_msgs)
    assert sp_en is not None and sp_en.explicit_max_chars == 110 and sp_en.explicit_max_sentences == 1
    assert "长期偏好" in reply_strategy_reminder(en_msgs)

    # 3. Calibration budget reserves headroom for thinking models.
    class _ThinkingProv(_ScriptProvider):
        _reasoning_reserve = 512
        _max_output_tokens = 2048

    tp = _ThinkingProv([[TextDelta("TLS encrypts network connections between clients and servers."), StreamEnd()]])
    cal = asyncio.run(calibrate_reply(tp, en_msgs, "TLS is a cryptographic protocol " * 6))
    assert cal.status == "calibrated"
    assert tp.requests[0].max_output_tokens >= 1024

    # 4. Zero-required custom domain tool hint is included in system environment.
    class _ZeroArgCheck(BaseTool):
        name = "check_schema"
        description = "check migration schema"
        parameters = {"type": "object", "properties": {"target": {"type": "string"}}, "required": []}
        read_only = True

        async def _execute(self, args):
            return Result('{"ok": true}')

    reg = Registry(tmp_path)
    reg.register(_ZeroArgCheck(tmp_path))
    p = _ScriptProvider([[TextDelta("done"), StreamEnd()]])
    ag = Agent(
        p,
        reg,
        cwd=str(tmp_path),
        permission_engine=PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u"),
        tool_loading="full",
    )
    conv = Conversation()
    conv.add_user("先调用 check_schema 检查。")
    _run(ag, conv)
    assert "无必填参数的工具（check_schema）" in p.requests[0].system.environment

