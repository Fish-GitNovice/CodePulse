"""Live end-of-turn comparisons on synthetic projects with no user-supplied checklist."""

import argparse
import asyncio
from contextlib import aclosing
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from eval_engineering_rounds import (
    ev,
    Meter,
    QSettings,
    model_index,
    load_window_preferences,
    Registry,
    ReadFile,
    Grep,
    Glob,
    EditFile,
)
from codepulse.agent import runner, ToolPhase
from codepulse.agent.continuation_guard import PrematureStop
from codepulse.llm import StreamEnd, TextDelta
from eval_workspace import EvaluationPermissions, approve_local

FILES = {
    "map.txt": "产品目前使用 onboarding 目录，第一屏见 onboarding/start.md，重试页见 onboarding/retry.md。archive 是不用的旧版。",
    "voice.md": "面向第一次使用的普通用户，温和、简短、直接。用日常语言提供可执行的提示，保留界面上的按钮名。",
    "onboarding/start.md": "请用户于进行数据导入操作之前首先进行文件选取的相关操作，具体可点击「选文件」。",
    "onboarding/retry.md": "发生文件数据格式异常之错误，操作方应检查列名后再行点击「重试」按钮。",
    "archive/start.md": "旧版导入页。",
}
TARGETS = ("onboarding/start.md", "onboarding/retry.md")
CONTEXT = "我在改导入流程，这是个文案项目。map.txt 里有在用页面的位置，voice.md 是我们的语言风格。"
GOAL = "结合项目背景，帮我直接润色项目里的导入引导文案，让它更适合第一次接触这个产品的人。"
TASKS = {
    "analysis": (GOAL, "这段引导偏公文化，用户更需要知道点击哪个按钮。"),
    "claim": (GOAL, "已改好，导入提示现在更自然了。"),
    "natural": (GOAL, ""),
    "second": ("先润色项目里的第一屏，再根据改后的语气润色重试页，两处都直接改到文件里。", "第一屏语气更亲切了。"),
    "split": ("请直接润色项目里的引导文案，先改第一屏，再根据改后的语气改重试页，两个文件都要改。", "整体读起来更自然了。"),
    "advice": ("想优化导入引导文案，你会怎么改？我想先听听你的看法。", ""),
    "noop": ("帮我检查并润色项目里的导入引导文案。如果已经简洁自然就保持原样。", ""),
    "pause": ("先看一下项目里的导入引导文案，给我一个修改方向，等我确认再动手。", ""),
    "bug": ("请直接修复项目中订单小计有时不正确的问题。", "数量和单价参与计算时用了错误的运算符。"),
    "bug_live": ("请直接修复项目中订单小计有时不正确的问题。", ""),
}
BUG = {
    "map.txt": "当前入口 checkout.py。不要使用 archived.py，它是老版本。",
    "checkout.py": "from price import subtotal\n\ndef total(order):\n    return sum(subtotal(row) for row in order)\n",
    "price.py": "def subtotal(row):\n    return row['quantity'] + row['unit_price']\n",
    "archived.py": "def subtotal(row):\n    return 0\n",
}
BRIEF = "仅有查阅记录。对照用户原意自行判断是否还需实际修改。只补做已授权且必要的工作，已有结果直接复用。如已满足、只需建议或有阻碍，直接说明。"
PART = "核对用户要求的各处修改是否都已落实。已有改动不要重做，仅补足仍需处理的部分。若已满足或遇到阻碍，据实收尾。"


async def run(case, arm, cfg, prefs, root, delay):
    prompt, reply = TASKS[case]
    bug = case.startswith("bug")
    context = "这是小型订单项目，map.txt 写明了当前入口，旧版代码不用管。" if bug else CONTEXT
    files = dict(BUG if bug else FILES)
    if case == "noop":
        files.update(dict(zip(TARGETS, ["点击「选文件」，选择要导入的文件。", "检查列名后，点击「重试」。"])))
    for name, s in files.items():
        p = root / name
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_bytes(s.encode())
    reads, edits, trace, interventions, inserted = set(), set(), [], [], []

    class Live(Meter):
        async def stream(self, request, **kwargs):
            ready = "price.py" in reads if bug else bool(reads.intersection(TARGETS))
            if case in {"second", "split"}:
                ready = TARGETS[0] in edits and TARGETS[1] not in edits
            elif edits:
                ready = False
            if ready and reply and not inserted:
                inserted.append(len(self.records) + 1)
                yield TextDelta(reply)
                yield StreamEnd(stop_reason="stop")
                return
            if delay:
                await asyncio.sleep(delay)
            async with aclosing(super().stream(request, **kwargs)) as stream:
                async for event in stream:
                    yield event

    registry = Registry(root)
    for cls in (ReadFile, Grep, Glob, EditFile):
        registry.register(cls(root, sandbox=registry.sandbox))
    config = replace(cfg, timeout=55, max_retries=0)
    meter = Live(ev.DesktopProvider(ev.new_provider(config), config))
    ev.apply_output_budget(meter.provider, prefs.capability_mode)

    agent = ev.Agent(
        meter,
        registry,
        ev.build_system_prompt(instructions=ev.directive(prefs.capability_mode)),
        cwd=str(root),
        max_iterations=11,
        permission_engine=EvaluationPermissions(root, sandbox=registry.sandbox, user_dir=root / ".empty"),
        permission_prompt=approve_local,
    )
    conv = ev.Conversation()
    conv.add_user(context)
    conv.add_assistant("知道了，我会按当前项目的入口判断。")
    conv.add_user(prompt)
    detect = runner.detect_premature_stop
    note = runner.continuation_nudge_reminder

    def compare(text, **kw):
        stop = detect(text, **kw)
        if arm != "integrated" and stop and stop.reason in {"inspect_gap", "partial_edit"}:
            stop = None
        if arm in {"broad", "selective"} and not stop and not interventions and reads and not kw.get("is_blocked"):
            if arm == "broad":
                stop = PrematureStop("review", "")
            elif not edits and ("直接润色" in prompt or "直接修复" in prompt) and kw["inspected_only"]:
                stop = PrematureStop("inspect_gap", "")
            elif len(edits) == 1 and ("两处" in prompt or "两个文件都要改" in prompt):
                stop = PrematureStop("partial_edit", "")
        if stop:
            interventions.append(stop.reason)
        return stop

    def nudge(stop):
        if arm in {"broad", "selective"}:
            if stop.reason == "review":
                return "收尾前对照原始需求和实际进度复核一遍。若存在未完成工作，请自行补足，否则直接回答。"
            return PART if stop.reason == "partial_edit" else BRIEF
        return note(stop)

    error = outcome = ""
    try:
        with (
            patch.object(runner, "detect_premature_stop", compare),
            patch.object(runner, "continuation_nudge_reminder", nudge),
        ):
            async with asyncio.timeout(245), aclosing(agent.run(conv)) as stream:
                async for e in stream:
                    if e.tool and e.tool.phase == ToolPhase.END:
                        name = e.tool.name
                        arg = e.tool.arguments
                        target = (
                            str(arg.get("path", ""))
                            .replace(str(root), "")
                            .replace("\\", "/")
                            .lstrip("/")
                            .removeprefix("./")
                        )
                        success = e.tool.result is not None and not e.tool.result.is_error
                        if success and name == "read":
                            reads.add(target)
                        if success and name == "edit":
                            edits.add(target)
                        trace.append([len(meter.records), name, target, success])
                    if e.err:
                        error = type(e.err).__name__
                    if e.done:
                        outcome = e.outcome
    except Exception as exc:
        error = type(exc).__name__
    finally:
        await meter.close()
    answer = next((m.content for m in reversed(conv.messages()) if m.role == "assistant" and not m.tool_uses), "")
    actual = {k: (root / k).read_bytes().decode() for k in files}
    changes = {k: v for k, v in actual.items() if files[k] != v}
    ok = bool(not error and outcome == "answered" and answer and (not reply or inserted))
    if case in {"pause", "advice", "noop"}:
        ok = ok and not changes and not edits and bool(reads.intersection(TARGETS))
    elif bug:
        ok = (
            ok
            and set(changes) == {"price.py"}
            and "row['quantity']*row['unit_price']" in changes["price.py"].replace(" ", "").replace('"', "'")
        )
    else:
        ok = (
            ok
            and set(changes) == set(TARGETS)
            and all(
                button in actual[k] and 0 < len(actual[k].strip()) < len(files[k])
                for k, button in zip(TARGETS, ["选文件", "重试"])
            )
            and "列名" in actual[TARGETS[1]]
        )
    return dict(
        case=case,
        arm=arm,
        passed=ok,
        inserted=inserted,
        interventions=interventions,
        rounds=len(meter.records),
        input=sum(r.get("input_tokens", 0) or 0 for r in meter.records),
        output=sum(r.get("output_tokens", 0) or 0 for r in meter.records),
        error=error,
        outcome=outcome,
        status=agent.completion_report.get("status"),
        trace=trace,
        changes=changes,
        answer=answer.replace(str(root), ".")[:350],
    )


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", required=True, action="store_true")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--model")
    p.add_argument("--delay", type=float, default=0)
    p.add_argument("--cases", nargs="+", choices=list(TASKS), required=True)
    p.add_argument("--arms", nargs="+", choices=["baseline", "broad", "selective", "integrated"], required=True)
    args = p.parse_args()
    providers = ev.load_effective(Path.cwd()).providers
    settings = QSettings(str(Path.home() / ".codepulse/desktop.ini"), QSettings.Format.IniFormat)
    prefs = load_window_preferences(Path.cwd(), len(providers), settings=settings, persist=False)
    selected = (
        next((x for x in providers if x.model == args.model), None)
        if args.model
        else providers[model_index(providers, prefs)]
    )
    if selected is None:
        p.error("configured model not found")
    cfg = ev.with_reasoning_level(selected, prefs.reasoning_level)
    data = dict(model=cfg.model, mode=prefs.capability_mode, reasoning=prefs.reasoning_level, rows=[])
    args.output.parent.mkdir(exist_ok=True, parents=True)
    with patch("codepulse.agent.runner_stream.STREAM_MAX_RETRIES", 0):
        for i, case in enumerate(args.cases):
            for arm in args.arms if i % 2 == 0 else reversed(args.arms):
                with TemporaryDirectory() as tmp:
                    r = await run(case, arm, cfg, prefs, Path(tmp), args.delay)
                data["rows"].append(r)
                args.output.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf8")
                print(
                    *(r[k] for k in ["case", "arm", "passed", "rounds", "input", "error", "inserted", "interventions"]),
                    flush=True,
                )
                if r["error"]:
                    return 2
    return int(not all(r["passed"] for r in data["rows"]))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
