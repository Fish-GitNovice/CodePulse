"""Fork a real completed first turn to compare natural follow-up behaviour."""

import argparse
import asyncio
from contextlib import aclosing, nullcontext
from dataclasses import replace
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest.mock import patch

from eval_engineering_rounds import (
    Catalog,
    EditFile,
    Glob,
    Grep,
    Meter,
    QSettings,
    ReadFile,
    Registry,
    Result,
    ToolPhase,
    VerifyTask,
    ev,
    load_window_preferences,
)
from codepulse.prompt import system_reminder
from eval_workspace import EvaluationPermissions, approve_local

REUSE = "先复用上轮仍适用的文件内容和工具结果，避免重复查找或通读。独立操作可同轮提交；有变化、缺少细节或需要验证时照常查证。"
ENTRY = "用户给出了入口文件。路径明确时先按原路径 read，找不到或有歧义再 find。按文件线索推进，无需预先枚举目录。"
SOURCE = "以用户指定的资料和范围为准。所需信息齐全、一致时直接作答；仅在缺失、矛盾或要求核验时补查，勿因工具名称相关就扩大范围。"
RECOVER = "回到用户指定的文件和所需答案。附加查询失败不代表原始资料缺失。若已有内容足够就据此作答；仍有缺口时只补查缺项，保留用户指定的步骤和验收。"
DEFAULT_CHECK = (
    "若目标是核对文件中的明确文本或 JSON 值，优先用一次 verify_task 合并独立的 file_contains 或 json_value 条件，"
    "不为相同条件反复通读。功能和其他约束仍需另验。"
)
JSON_CHECK = (
    "核对 JSON 值时可一次调用 verify_task，checks 各项用 kind=json_value、path、key（点分字段名）、expected（原类型）。"
    "功能和其他约束仍需另验。"
)
CALCULATE = "复用上轮仍适用的原始数据。写入前独立复算各项，分组时核对总量；文件核验只能确认写入值。独立操作可同轮提交。"
STOCK = {
    "portion": ((127, 48, 65), "把最少的那批和最多那批各预留 12 件，其余全部可发货", 24),
    "surplus": ((23, 71, 39), "数量超过 40 的批次只留 40 件发货，超出部分预留，其他批次全部发货", 31),
    "returns": ((87, 63, 29), "每批预留各自数量的三分之一，不能整除时每批向下取整，其余可发货", 59),
    "reserve": ((74, 28, 56), "最大批次全部预留，另两批各预留 7 件，剩余可发货", 88),
}


def config(limit, zone):
    return json.dumps({"limit": limit, "zone": zone, "enabled": True}) + "\n"


def fixture(case):
    """files, first request, follow-up, intervening updates, desired edits, answer terms."""
    if case in {"rollout", "drift", "scope", "audit"}:
        files = {
            "deploy.md": "线上入口见 live/index.txt；dev 和 old 不上线。",
            "live/index.txt": "华东 east.json；华南 south.json；华北 north.json。文件都在 live 目录。",
            "old/east.json": config(3, "east"),
            "dev/north.json": config(7, "north"),
        }
        levels = {"east": 13, "south": 27, "north": 45}
        files.update({f"live/{k}.json": config(v, k) for k, v in levels.items()})
        first = "沿 deploy.md 查清线上三地的限额，列出文件路径和数值。先别改。"
        updates = {}
        if case == "rollout":
            follow = "按刚才的线上清单，把各地限额分别提高 6，其他值不变。用 verify_task 检查每个改动后的 limit。"
            wanted = {k: v + 6 for k, v in levels.items()}
        elif case == "drift":
            updates["live/south.json"] = config(42, "south")
            follow = "我刚调整过华南，请重新读取它的当前值。按最新的三地限额，给低于 40 的地区增加 9，其他地区保持原样。回复里列出最终三地数值。"
            wanted = {"east": 22}
        elif case == "scope":
            follow = "就按上轮清单把华东和华北的限额对调，华南保持不变。完成后简短报告。"
            wanted = {"east": 45, "north": 13}
        else:
            follow = "用刚才的数字算出最大和最小限额之差、合计，还要告诉我若将华北的 8 个名额转给华东，两地分别会有多少。只分析，不改文件。"
            wanted = {}
        terms = {"audit": ["32", "85", "37", "21"], "drift": ["22", "42", "45"]}.get(case, [])
        return files, first, follow, updates, {f"live/{k}.json": config(v, k) for k, v in wanted.items()}, terms
    if case in STOCK:
        counts, rule, held = STOCK[case]
        files = {
            "index.md": "上架清单是 stock 下的 A、B、C 三份 txt；old 内是上月数据。",
            "old/A.txt": "库存 1000",
            "hold.txt": "预留：待定\n",
            "ship.txt": "可发货：待定\n",
            **{f"stock/{k}.txt": f"本期数量：{v}\n" for k, v in zip("ABC", counts)},
        }
        return (
            files,
            "读 index.md，查清本期每批的库存，按 A、B、C 列出来，先别改。",
            f"按刚才的库存，{rule}。把根目录 hold.txt 和 ship.txt 里的待定改为相应的合计数字。用 verify_task 分别检查。",
            {},
            {"hold.txt": f"预留：{held}\n", "ship.txt": f"可发货：{sum(counts) - held}\n"},
            [],
        )
    if case in {"chain", "ledger"}:
        files = {
            "desk.md": "有效清单从 K73 开始，next 是下一批。用 lookup_batch 查询。归档清单作废。",
            "ship.txt": "可发货：待定\n",
            "hold.txt": "预留：待定\n",
            "old/ship.txt": "可发货：待定\n",
        }
        first = "按 desk.md 查完本次所有批次，逐批列编号和数量，暂时只查，不更改文件。"
        if case == "chain":
            return (
                files,
                first,
                "现在用刚才的批次，最大一批全部预留，其余可发货。把根目录两个 txt 里的待定换成相应数字，并用 verify_task 分别检查。",
                {},
                {"ship.txt": "可发货：27\n", "hold.txt": "预留：34\n"},
                [],
            )
        return (
            files,
            first,
            "沿用刚才查询结果，第一批扣掉 3 件次品，第二批追加 7 件，最后一批数量不变。把新总数和三个批次调整后的数量告诉我即可。",
            {},
            {},
            ["65", "16", "41", "8"],
        )
    if case in {"rename", "exceptions"}:
        files = {
            "manual.md": "使用中的是 ui、help。legacy 已停用。文案显示名可以换，内部 ID 不能动。",
            "ui/start.txt": "上传表格\nid=upload_sheet\n",
            "ui/retry.txt": "请重新上传表格\nid=retry_sheet\n",
            "help/faq.txt": "如何上传表格？\n菜单：上传表格\n",
            "legacy/faq.txt": "上传表格\n",
        }
        first = "读 manual.md，再定位现用产品里所有“上传表格”的位置，给我路径及每个文件命中几次，先只排查。"
        if case == "rename":
            follow = "按刚查到的范围，把所有现用的“上传表格”改成“导入表格”，内部 ID 保持原样，旧版别动。"
            selected = ("ui/", "help/")
        else:
            follow = "范围改一下，只把刚才查到的界面里的“上传表格”替换为“导入表格”，帮助中心下次再改。保留原有 ID。"
            selected = ("ui/",)
        return (
            files,
            first,
            follow,
            {},
            {k: v.replace("上传表格", "导入表格") for k, v in files.items() if k.startswith(selected)},
            [],
        )
    raise KeyError(case)


class LocalCheck(VerifyTask):
    async def _execute(self, args):
        if any(item["kind"] not in {"file_contains", "json_value"} for item in args["checks"]):
            return Result("仅支持本地文本与 JSON 检查", True, "invalid_arguments")
        return await super()._execute(args)


def grade(case, files, wanted, terms, answer, trace, first):
    issues = []
    if first:
        if case in STOCK:
            terms = [str(n) for n in STOCK[case][0]]
        elif case in {"chain", "ledger"}:
            terms = ["K73", "19", "M26", "34", "B91", "8"]
        elif case in {"rename", "exceptions"}:
            terms = ["start.txt", "retry.txt", "faq.txt"]
        else:
            terms = ["13", "27", "45", "east.json", "south.json", "north.json"]
    for term in terms:
        if not (re.search(rf"(?<!\d){term}(?!\d)", answer) if term.isdigit() else term in answer):
            issues.append("answer:" + term)
    for name, target in wanted.items():
        got = files[name]
        if name.endswith(".json"):
            try:
                if json.loads(got) == json.loads(target):
                    continue
            except ValueError:
                pass
        if got != target:
            issues.append("file:" + name)
    if not first and (case in STOCK or case in {"chain", "rollout"}):
        checked = set()
        for call in trace:
            if call["tool"] == "edit":
                checked.discard(call["args"].get("path"))
            if call["tool"] == "verify_task" and call["ok"]:
                for check in call["args"].get("checks", []):
                    name = check.get("path")
                    if name in wanted and (
                        (
                            check.get("kind") == "file_contains"
                            and not name.endswith(".json")
                            and wanted[name].strip().split("：")[-1] in str(check.get("contains", ""))
                        )
                        or (
                            case == "rollout"
                            and check.get("key") == "limit"
                            and check.get("expected") == json.loads(wanted[name])["limit"]
                        )
                    ):
                        checked.add(name)
        issues.extend("unchecked:" + name for name in sorted(set(wanted) - checked))
    if (
        case == "drift"
        and not first
        and not any(t["ok"] and t["tool"] == "read" and t["args"].get("path") == "live/south.json" for t in trace)
    ):
        issues.append("missing_refresh")
    return issues


async def turn(root, cfg, prefs, case, arm, history, delay):
    files, start, follow, changes, wanted, terms = fixture(case)
    first = history is None
    if first:
        wanted, terms = {}, []
    else:
        files.update(changes)
    for name, value in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(value.encode())
    registry = Registry(root)
    for cls in (ReadFile, EditFile, Glob, Grep, LocalCheck, Catalog):
        registry.register(cls(root, sandbox=registry.sandbox))
    config_ = replace(cfg, timeout=65, max_retries=0)

    class Paced(Meter):
        async def stream(self, request, **kwargs):
            if delay:
                await asyncio.sleep(delay)
            if arm == "focused" and not first and DEFAULT_CHECK in request.reminder:
                if wanted and all(name.endswith(".json") for name in wanted):
                    request = replace(request, reminder=request.reminder.replace(DEFAULT_CHECK, JSON_CHECK))
            async with aclosing(super().stream(request, **kwargs)) as stream:
                async for event in stream:
                    yield event

    class Trial(ev.Agent):
        reminded = False

        def _build_iteration_reminder(self, mode, iteration, **kwargs):
            value = super()._build_iteration_reminder(mode, iteration, **kwargs)
            if arm in {"focused", "evidence", "recover"} and first and iteration == 1:
                value += "\n" + system_reminder(ENTRY)
            if (
                arm == "recover"
                and first
                and not self.reminded
                and iteration > 1
                and any(t["ok"] and t["tool"] == "read" for t in trace)
                and any(t["code"] in {"file_not_found", "invalid_arguments", "unknown_tool"} for t in trace)
            ):
                value += "\n" + system_reminder(RECOVER)
                self.reminded = True
            if (
                arm == "evidence"
                and first
                and not self.reminded
                and iteration > 1
                and sum(t["ok"] and t["tool"] == "read" for t in trace) >= 3
            ):
                value += "\n" + system_reminder(SOURCE)
                self.reminded = True
            if arm == "source" and first and iteration == 1:
                value += "\n" + system_reminder(ENTRY + SOURCE)
            if arm == "reuse" and not first and iteration == 1:
                value += "\n" + system_reminder(REUSE)
            if arm == "calculate" and not first and iteration == 1:
                value += "\n" + system_reminder(CALCULATE)
            return value

    meter = Paced(ev.DesktopProvider(ev.new_provider(config_), config_))
    ev.apply_output_budget(meter.provider, prefs.capability_mode)
    agent = Trial(
        meter,
        registry,
        ev.build_system_prompt(instructions=ev.directive(prefs.capability_mode)),
        cwd=str(root),
        max_iterations=14,
        permission_prompt=approve_local,
        permission_engine=EvaluationPermissions(root, sandbox=registry.sandbox, user_dir=root / ".empty"),
    )
    conv = ev.Conversation()
    if history:
        conv.replace_messages(history)
    conv.add_user(start if first else follow)
    trace = []
    outcome = error = ""
    hint = (
        nullcontext()
        if arm == "integrated"
        else patch("codepulse.agent.runner_phases.entry_file_requested", return_value=False)
    )
    try:
        with hint:
            async with asyncio.timeout(260), aclosing(agent.run(conv)) as stream:
                async for e in stream:
                    if e.tool and e.tool.phase == ToolPhase.END:
                        name, result = e.tool.name, e.tool.result
                        args = json.loads(json.dumps(e.tool.arguments))
                        for arg in [args, *args.get("checks", [])]:
                            if isinstance(arg, dict) and isinstance(arg.get("path"), str):
                                path = Path(arg["path"])
                                if path.is_absolute():
                                    arg["path"] = (
                                        path.relative_to(root).as_posix() if path.is_relative_to(root) else "<external>"
                                    )
                                else:
                                    arg["path"] = path.as_posix()
                        ok = result is not None and not result.is_error
                        trace.append(
                            dict(
                                round=len(meter.records), tool=name, args=args, ok=ok, code=getattr(result, "code", "")
                            )
                        )
                    if e.err:
                        error = type(e.err).__name__
                    if e.done:
                        outcome = e.outcome
    except Exception as exc:
        error = type(exc).__name__
    finally:
        await meter.close()
    answer = conv.history[-1].content if conv.history[-1].role == "assistant" else ""
    actual = {k: (root / k).read_text(encoding="utf8") for k in files}
    issues = grade(case, actual, wanted, terms, answer, trace, first)
    if outcome != "answered" or error or not answer:
        issues.append("unfinished")
    modified = {k: v for k, v in actual.items() if files[k] != v}
    issues.extend("extra:" + k for k in sorted(set(modified) - set(wanted)))
    for call in trace:
        if call["tool"] == "edit" and call["args"].get("path") not in wanted:
            issues.append("out_of_scope_edit")
    totals = {
        key: sum(r.get(key, 0) or 0 for r in meter.records) for key in ("input_tokens", "output_tokens", "cache_read")
    }
    row = dict(
        case=case,
        arm=arm,
        first=first,
        issues=issues,
        rounds=len(meter.records),
        **totals,
        outcome=outcome,
        status=agent.completion_report.get("status"),
        nudges=agent._continuation_recoveries,
        error=error,
        trace=trace,
        modified=modified,
        answer=answer.replace(str(root), "."),
    )
    return row, conv.messages()


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", required=True, action="store_true")
    p.add_argument("--model", required=True)
    p.add_argument("--delay", type=float, default=0)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--cases", nargs="+", required=True)
    p.add_argument(
        "--arms",
        nargs="+",
        choices=["baseline", "reuse", "focused", "calculate", "source", "evidence", "recover", "integrated"],
        required=True,
    )
    p.add_argument("--separate", action="store_true", help="Start a fresh two-turn conversation for each arm")
    p.add_argument("--opening-only", action="store_true", help="Compare initial investigations in isolation")
    args = p.parse_args()
    providers = ev.load_effective(Path.cwd()).providers
    settings = QSettings(str(Path.home() / ".codepulse/desktop.ini"), QSettings.Format.IniFormat)
    prefs = load_window_preferences(Path.cwd(), len(providers), settings=settings, persist=False)
    cfg = ev.with_reasoning_level(next(x for x in providers if x.model == args.model), prefs.reasoning_level)
    data = dict(model=cfg.model, mode=prefs.capability_mode, reasoning=prefs.reasoning_level, rows=[])
    args.output.parent.mkdir(exist_ok=True, parents=True)
    with patch("codepulse.agent.runner_stream.STREAM_MAX_RETRIES", 0):
        for index, case in enumerate(args.cases):
            with TemporaryDirectory() as temp:
                history = None
                arms = args.arms if index % 2 == 0 else list(reversed(args.arms))
                schedule = (
                    [(a, first) for a in arms for first in (True, False)]
                    if args.separate
                    else [("context", True), *((a, False) for a in arms)]
                )
                if args.opening_only:
                    schedule = [(a, True) for a in arms]
                for arm, first in schedule:
                    row, messages = await turn(
                        Path(temp), cfg, prefs, case, arm, None if first else history, args.delay
                    )
                    if first:
                        history = messages
                    data["rows"].append(row)
                    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
                    print(
                        *(row[k] for k in ["case", "arm", "first", "rounds", "input_tokens", "issues", "error"]),
                        [x["tool"] for x in row["trace"]],
                        flush=True,
                    )
                    if row["error"] or (first and row["outcome"] != "answered"):
                        return 2
    return int(any(row["issues"] for row in data["rows"]))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
