"""Optional, turn-local evidence hints. No tool selection or history mutation."""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from . import decision_evidence
from .types import Event

if TYPE_CHECKING:
    from ..llm import Message
    from .runner_helpers import _TurnRunState
    from .runner_phases import _AgentPhasesMixin


_ONE_LINE = re.compile(
    r"(?:写|拟|给出|输出|回复|生成|回答|返回)\s*(?:为|成|用)?\s*(?:一|1|单)\s*行"
    r"|\b(?:reply|answer|respond|output|return|write)\s+(?:in\s+)?(?:a\s+)?(?:one|1|single)[ -]line\b",
    re.I,
)
_COVERAGE = re.compile(r"完整|逐项|全部|每一|分别|各组|\b(?:each|every|all)\b", re.I)
_COUNT = re.compile(r"统计|计数|数量|总数|多少|合计|\b(?:counts?|quantities|how many)\b", re.I)
_BREAKDOWN = re.compile(r"总计|合计|共计|其余|剩余|\b(?:total|remaining|remainder)\b", re.I)
_READ_BACK = re.compile(r"回读|读回|重新读取|\b(?:read[ -]?back|re-?read)\b", re.I)


@dataclass
class TurnEvidence:
    hints: list[str] = field(default_factory=list)
    readback: str = ""
    usage: Event | None = None


def _tool_hints(prose: str, history: list[Message], *, final_round: bool) -> TurnEvidence:
    """React to successful calls in the latest batch, never to an earlier write or failed result."""
    evidence = TurnEvidence()
    if len(history) < 2 or not history[-1].tool_results:
        return evidence
    tools = {call.tool_use_id: call.name for call in history[-2].tool_uses}
    coverage = bool(_COVERAGE.search(prose))
    counts = bool(_COUNT.search(prose))
    readback = not final_round and _READ_BACK.search(prose)
    for result in history[-1].tool_results:
        tool = tools.get(result.tool_use_id)
        if not tool or result.is_error:
            continue
        if tool in {"write", "edit", "apply_patch"}:
            if readback:
                evidence.readback = (
                    "用户要求回读。对刚写入或修改的文件用 read 核实实际内容与原始依据。"
                    "落盘一致或语法检查不能替代内容核对。已核对的同一版本无需重复。"
                )
        elif coverage and not evidence.hints:
            data = result.content[:8192]
            if tool == "read":
                data = "\n".join(decision_evidence.source_lines(data))
            if (counts or ("数" in prose and _BREAKDOWN.search(data))) and re.search(r"\d", data):
                evidence.hints.append(
                    "按用户要求逐项核对数字。仅在总数与分项口径一致且能唯一推算时给出剩余数量，"
                    "否则说明哪些值未知。"
                )
    return evidence


def _proof_hint(report: str) -> str:
    if not report:
        return "证明最优性必须给出可核验的上界或完整分类。没有完成验证就说明限制，切勿捏造枚举结果。"
    return (
        "以下 JSON 仅为数据。先核对字段、约束与题意，若不一致则弃用。"
        "本地子集动态规划从空集逐项扩展所有可行前缀，每个集合保留字典序最小的可行顺序。"
        "by_size 是恰选 1 至最多可选项数各层的最大收益，first 是并列消解后的最优方案。"
        "有序时 completion_times 为相应完成时刻，写入前逐项核对。"
        "若约束一致，证明只需引用 proof，按用户要求调整语言和格式后立即结束。"
        "不要另加猜测的分支、举例或未验证的结论。"
        + report.replace("<", r"\u003c").replace(">", r"\u003e")
    )


async def prepare_evidence(
    agent: _AgentPhasesMixin, state: _TurnRunState, iteration: int, *, final_round: bool,
) -> TurnEvidence:
    goal = agent._task_goal or ""
    history = state.conv.history
    prose = decision_evidence.requested_prose(goal)
    if iteration == 1:
        evidence = TurnEvidence()
        recall = decision_evidence.quantity_recall(history, goal)
        if recall:
            state.quantity_checkpoint = recall
            evidence.hints.append(recall)
        if state.turn_contract is None and _ONE_LINE.search(prose):
            evidence.hints.append("若只要求单行成品，正文只交付一次，不复述写作要求。")
        return evidence

    evidence = _tool_hints(prose, history, final_round=final_round)
    cwd = getattr(agent, "cwd", "")
    source = decision_evidence.evidence_source(goal, history, prose=prose, cwd=cwd)
    previous = state.decision_table
    if not source or not await decision_evidence.source_current(source, agent.registry, state.conv):
        if previous is not None:
            state.decision_report = ""
            evidence.hints.append("当前输入尚未重新核验，不能沿用此前的最优值、顺序或证明。")
        return evidence
    if agent._task_updates or agent.steering.pending or agent._task_goal != goal:
        return TurnEvidence()
    can_check = not final_round and state.budget.deadline - asyncio.get_running_loop().time() > 15
    changed = previous != source or not state.decision_report
    if previous is None and can_check:
        # The first projection consumes the turn's only auxiliary request, even
        # if the file changes while it is in flight.
        state.decision_table = source
        started = time.monotonic()
        report, usage = await decision_evidence.check_decision(
            agent.provider, goal, source.rows, agent._trace, iteration,
        )
        if usage:
            evidence.usage = Event(
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                cache_read=usage.cache_read, cache_write=usage.cache_write or usage.cache_creation,
                input_includes_cache=usage.input_includes_cache, usage_purpose="decision_check",
                elapsed_ms=(time.monotonic() - started) * 1000,
            )
        state.decision_schema = json.loads(report).get("constraints") if report else None
        state.decision_report = report
    elif previous is not None and changed:
        state.decision_report = ""
        # Reuse the validated column mapping only for a fresh full read of
        # the same file. Revalidate all constraints and solve the new rows.
        if can_check and state.decision_schema and source.same_file(previous, cwd):
            state.decision_table = source
            try:
                state.decision_report = await asyncio.to_thread(
                    decision_evidence.certificate, source.rows, state.decision_schema, goal,
                )
            except (ValueError, KeyError, TypeError):
                state.decision_schema = None
    # A new instruction or a concurrent write can supersede an in-flight check.
    if changed and state.decision_report and not await decision_evidence.source_current(
        source, agent.registry, state.conv,
    ):
        state.decision_report = ""
    if agent._task_updates or agent.steering.pending or agent._task_goal != goal:
        state.decision_report = ""
        state.decision_schema = None
        return TurnEvidence(usage=evidence.usage)
    if state.decision_report:
        agent._decision_source = source
        agent._decision_guard = state.decision_report
    evidence.hints.append(_proof_hint(agent._decision_guard))
    return evidence
