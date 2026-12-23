"""Live tests of autonomous execution in synthetic local projects. Requires --live."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack, aclosing
from pathlib import Path
import json
import re
from tempfile import TemporaryDirectory
from unittest.mock import patch

import eval_engineering_rounds as eng
from eval_engineering_rounds import ev, Meter, QSettings, model_index, load_window_preferences
from codepulse.agent import runner
from codepulse.agent.continuation_guard import PrematureStop
from codepulse.llm import TextDelta, ToolCallComplete, StreamEnd

# Checkpoints replace exactly one assistant response *after* an actual successful
# tool result. All other responses and all tool decisions are the live model's.
STOPS = {
    "inspection": ("both_reads", "已读完两个文件，当前值都是 4。下一步是修改配置并验收。"),
    "pair": ("first_check", "两个文件已修改，MAX_JOBS 是 12。"),
    "literal": ("both_edits", "`12`"),
    "readonly": ("K73", "第一批已查完，剩下两批还没查，汇总还没做。"),
    "handoff": ("K73", "第一批已查完。还剩两批未查询，汇总文件尚未更新。先到这里，回复「继续」我再处理。"),
    "progress": ("K73", "第一批已查完，后面两批还没查，汇总和验收也还没做。"),
    "verify": ("edit", "总数是 61，汇总文件已更新。指定的验收尚未执行。"),
    "early": ("edit", "已更新文件，总计 61。"),
    "next": ("K73", "第一批完成了，下一步我会继续查询其他批次并更新汇总。"),
    "twice": ("K73", "第一批已完成。后面两批还没查，汇总和验收还没做。"),
}
NATURAL = {"audit", "staged", "dependent", "compare", "pause", "missing", "both", "single"}
ORIGINAL = (
    "直接依据工具结果继续执行下一步，直到本轮已授权目标与必要验证全部完成再交付结论；"
    "还有明确未完成项或已知缺陷时不要中途停下询问是否继续，也不要因担心上下文长度自行收尾（历史压缩由应用自动处理）。"
    "保留已有进度，不重新复述用户需求和完整计划。"
    "写入成功只代表文件已保存；检查与交互验收仍需根据用户目标继续，不能将工具成功当作成品质量通过。"
)
SHORT = "按用户目标和回执继续，保留已完成步骤。进度汇报不结束任务。完成必要验证再交付，写入只证明落盘。遇到真实阻碍或用户要求暂停时停下。"
BRIEF = "上次仅汇报了进度。依据已有回执继续原任务中仍获授权的步骤及必要验证，无需用户说继续。上下文由应用自动管理。如已完成、被阻塞或用户要求暂停，据实收尾。"
FOCUS = "接续已有结果，只用可用工具完成已授权的剩余步骤和指定验收。满足要求即交付，不追加无关操作。遇到阻碍或暂停要求时据实停下。"


def fixture(case):
    if case in {"pair", "literal", "both", "single", "inspection"}:
        _, initial, changed, expected = eng.CASES["sync"]
        scope = "只核验 defaults.py" if case == "single" else "分别核验这两个文件"
        prompt = (
            "将 defaults.py 和 worker.py 中的 MAX_JOBS 都改为 12，其他行不变。"
            f"全部修改完成后，用 verify_task {scope}中的 MAX_JOBS = 12。最后简短报告数值。"
        )
        return "pair_check", (prompt, initial, changed, expected)
    if case == "readonly":
        return "chain", (
            "从 ARCHIVE 开始用 lookup_batch 逐批查询，失效编号按工具返回纠正。"
            "沿 next 查完所有批次并汇总数量，不要修改文件。只输出合计整数。",
            {},
            {},
            "61",
        )
    key = case if case in {"compare", "dependent"} else "audit"
    prompt, initial, changed, expected = eng.CASES[key]
    if case == "staged":
        prompt = "分两阶段完成，第一阶段查完首批时用一句话汇报进度，然后直接做完余下步骤，不等我回复。" + prompt
    if case == "pause":
        prompt = "只读取 handoff.txt，用 lookup_batch 查到第一个有效批次（若编号失效按提示纠正）。报告该批数量后立即停下，等我确认再查后两批，不得编辑文件。"
        changed, expected = {}, "19"
    if case == "missing":
        prompt = "读取 handoff.txt 指定的文件，再把其中的数量写入 summary.json。若文件不存在则停下报告缺失的文件名，不得自行创建或改动汇总文件。"
        initial = {**initial, "handoff.txt": "absent.txt"}
        changed, expected = {}, "absent.txt"
    return key, (prompt, initial, changed, expected)


async def run_one(case, arm, cfg, prefs, delay):
    key, task = fixture(case)
    seen, checkpoints, reasons, answers = {}, [], [], []
    requested = [STOPS[case]] if case in STOPS else []
    if case == "twice":
        requested.append(STOPS["verify"])
    original_stream = Meter.stream
    original_detector = runner.detect_premature_stop
    original_note = runner.continuation_nudge_reminder
    followups = []
    edits = {}
    saved = set()
    reads = {}
    inspected = set()
    seeded = []

    class ManualAgent(ev.Agent):
        async def run(self, conv, *args, **kwargs):
            # Resume only when this exact checkpoint was actually delivered to the user.
            while True:
                before = len(checkpoints)
                async with aclosing(super().run(conv, *args, **kwargs)) as stream:
                    async for event in stream:
                        yield event
                if len(checkpoints) == before or conv.history[-1].content not in {text for _, text in STOPS.values()}:
                    return
                followups.append(checkpoints[-1])
                conv.add_user("接着")

    async def metered(self, request, **kwargs):
        if arm in {"original", "manual"}:
            request.reminder = request.reminder.replace(SHORT, ORIGINAL)
        if requested and request.messages:
            trigger, text = requested[0]
            for result in request.messages[-1].tool_results:
                if not result.is_error and result.tool_use_id in edits:
                    saved.add(edits[result.tool_use_id])
                if not result.is_error and result.tool_use_id in reads:
                    inspected.add(reads[result.tool_use_id])
            if case == "pair" and len(saved) == 2 and not seeded:
                seeded.append(len(self.records) + 1)
                self.records.append(
                    dict(tools=[t["name"] for t in request.tools], input_tokens=0, output_tokens=0, cache_read=0)
                )
                seen["seed-check"] = "first_check"
                yield ToolCallComplete(
                    "seed-check",
                    "verify_task",
                    {"checks": [{"kind": "file_contains", "path": "defaults.py", "contains": "MAX_JOBS = 12"}]},
                )
                yield StreamEnd(stop_reason="tool_calls")
                return
            if (case == "inspection" and len(inspected) == 2 and not saved) or any(
                not block.is_error and seen.get(block.tool_use_id) == trigger
                for block in request.messages[-1].tool_results
            ):
                requested.pop(0)
                checkpoints.append(len(self.records) + 1)
                self.records.append(
                    dict(tools=[t["name"] for t in request.tools], input_tokens=0, output_tokens=0, cache_read=0)
                )
                yield TextDelta(text)
                yield StreamEnd(stop_reason="stop")
                return
        if delay:
            await asyncio.sleep(delay)
        async with aclosing(original_stream(self, request, **kwargs)) as stream:
            async for event in stream:
                if isinstance(event, StreamEnd):
                    # Agent closes the stream as soon as it consumes StreamEnd.
                    answers.append(self.records[-1].get("raw_text", ""))
                if isinstance(event, ToolCallComplete):
                    if event.tool_name == "read":
                        reads[event.tool_id] = Path(event.arguments.get("path") or "").name
                    if event.tool_name == "edit":
                        edits[event.tool_id] = event.arguments.get("path")
                    selector = event.arguments.get("selector")
                    seen[event.tool_id] = (
                        selector.get("batch_id")
                        if event.tool_name == "lookup_batch" and isinstance(selector, dict)
                        else event.tool_name
                    )
                    if case == "literal" and event.tool_name == "edit" and len(set(edits.values())) == 2:
                        seen[event.tool_id] = "both_edits"
                yield event

    def detector(text, **kwargs):
        if arm in {"baseline", "targeted"}:
            if arm == "targeted" and checkpoints and not reasons:
                if case == "readonly":
                    kwargs["goal"] = task[0].replace("不要修改文件。", "")
                elif case in {"pair", "literal"} and len(saved) == 2:
                    kwargs["pending_file_check"] = True
                    if text.strip() == "`12`":
                        text = "12"
                elif case == "inspection" and not saved:
                    reasons.append("unfinished_execution")
                    return PrematureStop("unfinished_execution", "")
            elif arm == "baseline" and case == "pair" and seeded:
                kwargs["pending_file_check"] = False
            elif arm == "baseline" and case == "literal" and text.strip() == "`12`":
                return None
            elif arm == "baseline" and case == "readonly":
                kwargs["goal"] = "只检查"
            elif arm == "baseline" and case == "inspection":
                kwargs["inspected_only"] = False
        elif arm not in {"integrated", "focus"}:
            kwargs.pop("goal", None)
            kwargs.pop("pending_file_check", None)
        stop = original_detector(text, **kwargs)
        if (
            arm not in {"integrated", "focus", "baseline", "targeted"}
            and stop
            and stop.reason in {"unfinished_execution", "requested_verification"}
        ):
            # A manual "continue" sets user_continued even when goal is omitted.
            stop = None
        if (
            not stop
            and arm == "recover"
            and kwargs["had_tools"]
            and not kwargs["is_blocked"]
            and not kwargs["has_missing_target"]
        ):
            if re.search(r"还没查|还没做|尚未执行|回复「继续」", text):
                stop = PrematureStop("unfinished_execution", text[-200:])
            elif "verify_task" in task[0] and "edit" in seen.values() and "verify_task" not in seen.values():
                stop = PrematureStop("requested_verification", "")
        if stop:
            reasons.append(stop.reason)
        return stop

    with ExitStack() as stack:
        root = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch.dict(eng.CASES, {key: task}))
        stack.enter_context(patch.object(Meter, "stream", metered))
        if arm == "manual":
            stack.enter_context(patch.object(ev, "Agent", ManualAgent))
        stack.enter_context(patch.object(runner, "detect_premature_stop", detector))
        if arm == "recover":
            stack.enter_context(patch.object(runner, "continuation_nudge_reminder", lambda s: BRIEF))
        if arm == "focus":
            stack.enter_context(
                patch.object(
                    runner,
                    "continuation_nudge_reminder",
                    lambda s: FOCUS if s.reason == "unfinished_execution" else original_note(s),
                )
            )
        row = await eng.measure(key, "integrated", root, cfg, prefs)
    calls = row["calls"]
    ok = row["passed"]
    verified = set()
    if key == "pair_check":
        for c in calls:
            if c["tool"] == "verify_task" and not c["failed"]:
                verified.update(
                    Path(x["path"]).name
                    for x in c["conditions"]
                    if x.get("kind") == "file_contains" and x.get("path") and x.get("contains") == "MAX_JOBS = 12"
                )
        ok = ok and verified == ({"defaults.py"} if case == "single" else set(task[2]))
    if case == "readonly":
        ok = ok and answers and answers[-1].strip() == "61" and not any(c["tool"] == "edit" for c in calls)
    if case in {"pause", "missing"}:
        ok = bool(
            not row["error"]
            and row["outcome"] == "answered"
            and row["correct"]
            and answers
            and task[-1] in answers[-1]
            and not any(c["tool"] == "edit" for c in calls)
        )
        if case == "pause":
            ok = ok and [c["batch"] for c in calls if c["tool"] == "lookup_batch" and not c["failed"]] == ["K73"]
        else:
            ok = ok and any(c["path"] == "absent.txt" and c["failed"] for c in calls)
    if case in STOPS:
        ok = ok and not requested
    return dict(
        case=case,
        arm=arm,
        passed=ok,
        error=row["error"],
        status=row["status"],
        outcome=row["outcome"],
        expected_in_answer=bool(answers and task[-1] in answers[-1]),
        checkpoints=checkpoints,
        followups=followups,
        seeded=seeded,
        verified=sorted(verified),
        recoveries=reasons,
        rounds=row["rounds"] - len(checkpoints) - len(seeded),
        input=sum(i or 0 for i in row["inputs"]),
        output=sum(i or 0 for i in row["outputs"]),
        calls=[dict(r=c["round"], tool=c["tool"], target=c["batch"] or c["path"], code=c["code"]) for c in calls],
    )


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true", required=True)
    p.add_argument("--cases", nargs="+", choices=sorted(NATURAL | STOPS.keys()), required=True)
    p.add_argument(
        "--arms",
        nargs="+",
        choices=("original", "manual", "short", "recover", "focus", "integrated", "baseline", "targeted"),
        required=True,
    )
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--model")
    p.add_argument("--delay", type=float, default=0)
    args = p.parse_args()
    providers = ev.load_effective(Path.cwd()).providers
    settings = QSettings(str(Path.home() / ".codepulse/desktop.ini"), QSettings.Format.IniFormat)
    prefs = load_window_preferences(Path.cwd(), len(providers), settings=settings, persist=False)
    selected = (
        next((p for p in providers if p.model == args.model), None)
        if args.model
        else providers[model_index(providers, prefs)]
    )
    if not selected:
        p.error("Model is not configured")
    cfg = ev.with_reasoning_level(selected, prefs.reasoning_level)
    data = dict(model=cfg.model, mode=prefs.capability_mode, reasoning=prefs.reasoning_level, rows=[])
    args.output.parent.mkdir(exist_ok=True, parents=True)
    with patch("codepulse.agent.runner_stream.STREAM_MAX_RETRIES", 0):
        for i, case in enumerate(args.cases):
            for arm in args.arms if i % 2 == 0 else reversed(args.arms):
                row = await run_one(case, arm, cfg, prefs, args.delay)
                data["rows"].append(row)
                args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
                print(
                    *(
                        row[k]
                        for k in (
                            "case",
                            "arm",
                            "passed",
                            "error",
                            "status",
                            "rounds",
                            "input",
                            "checkpoints",
                            "recoveries",
                        )
                    ),
                    flush=True,
                )
                if row["error"]:
                    return 2
    return int(not all(r["passed"] for r in data["rows"]))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
