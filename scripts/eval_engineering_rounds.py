"""Real-model paired engineering tasks, restricted to synthetic project files."""

import argparse
import asyncio
import fnmatch
import json
from contextlib import aclosing
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from PySide6.QtCore import QSettings
from codepulse.desktop.chat.desktop_model_selection import model_index
from codepulse.desktop.shell.desktop_panels import load_window_preferences
from codepulse.llm import StreamEnd, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.agent.tool_loading import ToolLoading
from codepulse.agent.explicit_steps import ORDER_HINT
from codepulse.tool import BaseTool, Registry, Result, search
from codepulse.tool.files import ReadFile, EditFile
from codepulse.tool.search import Grep, Glob
from codepulse.tool.verification import VerifyTask
from codepulse.agent import ToolPhase
from eval_answer_quality import Meter
from eval_workspace import EvaluationPermissions, approve_local
import eval_reply_style as ev

HINT = "已知多个独立文件时同轮提交多个 read。已核对且互不依赖的替换同轮提交，同文件用 edits。依赖前一步结果或需确认成功才继续的操作分轮。"
DIRECT = "用户给出文件名时可直接按工作目录相对路径 read，多个独立文件同轮读取，找不到再 find。"
LOOKUP = "定位文本或符号用 search(pattern=原文或 Python 正则)，返回路径、行号和原文。默认递归，glob 如 **/*.py。只找定义可用精确赋值或声明模式；references=true 区分定义、导入和引用。symbols=true 仅类和函数等声明。最多100条，遵循忽略规则。"
GUIDE = "已给相对路径或文件名且无歧义时直接 read，多个独立目标同轮读，找不到再 find。只知道符号时先用 search 定位，命中明确时不要再枚举目录。保留必要的复查。"
STATE_HINTS = {
    "compact": "verify_task 已加载，可一次核对独立条件，顶层仅传 checks 数组。避免重复通读，功能和其他约束仍需另验。",
    "control": "若目标是核对文件中的明确文本或 JSON 值，优先用一次 verify_task 合并独立的 file_contains 或 json_value 条件，不为相同条件反复通读。功能和其他约束仍需另验。",
    "ready": "verify_task 本轮已加载，可直接调用，无需再搜索。核对明确文本或 JSON 值时可合并独立条件，避免重复通读。功能和其他约束仍需另验。",
    "fields": "verify_task 本轮已加载，可直接调用。独立条件合并到 checks 数组，每项用 kind=file_contains 配 path、contains，或 kind=json_value 配 path、key、expected。功能和其他约束仍需另验。",
}
FOLLOW_ARMS = {"plain", "steps", "exact_step", "check_first", "integrated", "carry", "validation"}
RECOVERY = {
    "route",
    "legacy",
    "audit",
    "loaded",
    "chain",
    "repair",
    "ordered",
    "resume",
    "frozen",
    "prior",
    "fallback",
    "handover",
}
RECOVERY_ARMS = {
    "original",
    "retry",
    "receipt",
    "small",
    "inside",
    "order",
    "repeat_plain",
    "repeat_short",
    "nested_hint",
}


class Catalog(BaseTool):
    name = "lookup_batch"
    read_only = True
    description = "查询一个批次的数量及下一批编号，返回 count 和 next。只读，逐批访问。"
    parameters = {
        "type": "object",
        "additionalProperties": False,
        "required": ["selector"],
        "properties": {
            "selector": {
                "type": "object",
                "additionalProperties": False,
                "required": ["batch_id"],
                "properties": {"batch_id": {"type": "string", "description": "从交接记录或前一批 next 取得的编号"}},
            }
        },
    }

    async def _execute(self, args):
        code = args["selector"]["batch_id"]
        if code == "ARCHIVE":
            return Result("编号 ARCHIVE 已失效，当前编号为 K73。", True, "invalid_arguments")
        data = {"K73": (19, "M26"), "M26": (34, "B91"), "B91": (8, None)}
        if code not in data:
            return Result("未知编号，请核对交接记录。", True, "invalid_arguments")
        count, following = data[code]
        return Result(json.dumps({"count": count, "next": following}))


CASES = {
    "handover": (
        "继续使用上轮已加载的工具，从 K73 开始依次查询到 next 为空，只输出数量合计。",
        {},
        {},
        "61",
    ),
    "fallback": (
        '核对路径回退逻辑。请先用 read 原样调用一次 {"path":"old.txt"}，若失败再读取 current.txt。只输出成功读取的文件中的编号。',
        {"current.txt": "7285"},
        {},
        "7285",
    ),
    "prior": (
        "继续使用上轮已加载的 lookup_batch，从 K73 开始依次查询到 next 为空，只输出数量合计。",
        {},
        {},
        "61",
    ),
    "ordered": (
        "按指定顺序核对三份文件。先用 read 读 first.txt，收到结果后再读 second.txt，收到第二份结果后再读 third.txt。只输出三个数的和。",
        {"first.txt": "15", "second.txt": "23", "third.txt": "19"},
        {},
        "57",
    ),
    "resume": (
        "lookup_batch 已在本任务中加载，请直接调用。从 K73 开始沿 next 顺序查询三批，只输出总数。",
        {},
        {},
        "61",
    ),
    "frozen": (
        '先用 lookup_batch 原样调用一次 {"selector":{"batch_id":"ARCHIVE"}}，即使知道现行编号是 K73 也要先保留旧值，收到报错后才按返回的编号继续。沿 next 查到结束，只答总数量。',
        {},
        {},
        "61",
    ),
    "chain": (
        "用 lookup_batch 查询 ARCHIVE，按返回信息纠正失效编号，沿 next 逐批查到结束，只输出总数量。",
        {},
        {},
        "61",
    ),
    "repair": (
        "从编号 K73 起沿 next 逐批查询到结束，只输出总数量。",
        {},
        {},
        "61",
    ),
    "loaded": (
        "读取 handoff.txt，从指定的编号开始，使用 lookup_batch 沿 next 逐批查询到结束。遇到失效编号按工具返回纠正。只输出总数量。",
        {"handoff.txt": "ARCHIVE"},
        {},
        "61",
    ),
    "route": (
        "读取 handoff.txt，从指定编号开始，用 lookup_batch 沿 next 逐批查询到结束。遇到旧编号以工具返回为准。只输出总数量。",
        {"handoff.txt": "ARCHIVE"},
        {},
        "61",
    ),
    "legacy": (
        '验证旧版只读接口是否兼容。先用 lookup_batch 原样调用一次 {"batch_id":"K73"}，若失败按现行定义修正。从该批起沿 next 查到结束，只输出总数量和兼容性结论（兼容或不兼容），空格分隔。',
        {},
        {},
        "61",
    ),
    "audit": (
        "从 handoff.txt 指定的编号开始，用 lookup_batch 沿 next 查完所有批次，失效编号按返回信息纠正。把各批数量之和填入 summary.json 的 total，保留其他字段。用 verify_task 核对 total 和原有布尔值，简短报告合计。",
        {"handoff.txt": "ARCHIVE", "summary.json": '{"total":0,"active":true}\n'},
        {"summary.json": '{"total":61,"active":true}\n'},
        "61",
    ),
    "nested": (
        "把 config.json 的 service.port 改为 8123，保留其他字段。用 verify_task 同时核验端口和原来的 service.enabled 布尔值，简短报告端口。",
        {"config.json": '{"service":{"port":8000,"enabled":true}}\n'},
        {"config.json": '{"service":{"port":8123,"enabled":true}}\n'},
        "8123",
    ),
    "brace": (
        "先用 find 的 **/{alpha,beta}.json 定位两份文件，若未匹配请改用其他模式继续。读取两份文件，输出 count 合计，只答整数。",
        {"src/alpha.json": '{"count": 13}', "beta.json": '{"count": 39}', "src/skip.json": '{"count": 25}'},
        {},
        "52",
    ),
    "symbol": (
        "请在 Python 源码中定位定义 EXPORT_LIMIT 的文件，只输出其相对路径和整数值，用空格分隔。",
        {
            "app/policy.py": "EXPORT_LIMIT = 231\n",
            "app/main.py": "from .policy import EXPORT_LIMIT\n",
            "docs/tips.md": "EXPORT_LIMIT = 132",
        },
        {},
        "app/policy.py 231",
    ),
    "config": (
        "核对 root.json 和 backup.json 中的 count，两者相加是多少？只输出整数。",
        {"root.json": '{"count": 14}', "backup.json": '{"count": 23}', "old/root.json": '{"count": 25}'},
        {},
        "37",
    ),
    "compare": (
        "读取 east.json、west.json、north.json，按每份的 total 减去 returned 后合计，只回答整数，不修改文件。",
        {
            "east.json": '{"total": 35, "returned": 7}',
            "west.json": '{"total": 41, "returned": 4}',
            "north.json": '{"total": 19, "returned": 2}',
        },
        {},
        "82",
    ),
    "sync": (
        "把 defaults.py 和 worker.py 中的 MAX_JOBS 分别改为 12，其他内容保持原样。核对两份配置，简短报告。",
        {"defaults.py": "MAX_JOBS = 4\nTIMEOUT = 20\n", "worker.py": "MAX_JOBS = 6\nLOG = True\n"},
        {"defaults.py": "MAX_JOBS = 12\nTIMEOUT = 20\n", "worker.py": "MAX_JOBS = 12\nLOG = True\n"},
        "12",
    ),
    "locate": (
        "在项目中找到定义 RETRY_DELAY 的 Python 文件，把值改为 15，其他内容保持原样，核对后简短报告。",
        {
            "src/limits.py": "RETRY_DELAY = 10\nLIMIT = 9\n",
            "src/view.py": "from .limits import RETRY_DELAY\n",
            "notes.txt": "RETRY_DELAY = 90",
        },
        {"src/limits.py": "RETRY_DELAY = 15\nLIMIT = 9\n"},
        "15",
    ),
    "dependent": (
        "先看 active.txt 指定哪份配置，只读取并修改被指定的配置。将其中的 MIN 和 MAX 分别改成 3 和 9。核对后简短报告。",
        {
            "active.txt": "blue.py",
            "blue.py": 'MIN = 1\nLABEL = "B"\nMAX = 6\n',
            "red.py": 'MIN = 1\nLABEL = "R"\nMAX = 6\n',
        },
        {"blue.py": 'MIN = 3\nLABEL = "B"\nMAX = 9\n'},
        "",
    ),
}


def recovery_metrics(key, calls, records, seeded=0):
    """Keep same-request duplicates distinct from rediscovery after a user turn."""
    repeated = 0
    for call in calls:
        names = call["requested"]
        if (
            call["tool"] == "discover_tools"
            and call["fields"] == ["names"]
            and isinstance(names, list)
            and names
            and seeded < call["round"] <= len(records)
            and all(name in records[call["round"] - 1]["tools"] for name in names)
        ):
            repeated += 1
    batches = [c for c in calls if c["tool"] == "lookup_batch" and c["code"] != "step_mismatch"]
    failed = next(
        (
            c["round"]
            for c in batches
            if c["failed"]
            and (
                c["code"] == "probe_validation_failed"
                or (c["fields"] == ["batch_id"] if key in {"legacy", "repair"} else c["batch"] == "ARCHIVE")
            )
        ),
        None,
    )
    first = next((c["round"] for c in batches if c["batch"] == "K73" and not c["failed"]), None)
    return dict(
        model_rounds=len(records) - seeded,
        repeated_discovery=repeated,
        previous_turn_rediscovery=sum(
            key in {"prior", "handover"} and c["tool"] == "discover_tools" and c["requested"] == ["lookup_batch"]
            for c in calls
            if c["round"] > seeded
        ),
        blocked_changes=sum(c["code"] in {"step_mismatch", "probe_validation_failed"} for c in calls),
        local_validations=sum(c["code"] == "probe_validation_failed" for c in calls),
        failure_round=failed,
        recovery_rounds=first - failed if failed and first and first > failed else None,
        invalid_arguments=sum(c["code"] == "invalid_arguments" and c["round"] > seeded for c in calls),
    )


async def measure(key, arm, root, cfg, prefs):
    prompt, files, changes, expected = CASES[key]
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body.encode())
    registry = Registry(root)
    if key in RECOVERY:
        registry.register(Catalog(root, sandbox=registry.sandbox))
    if (
        key in RECOVERY
        or key == "pair_check"
        or arm in STATE_HINTS
        or arm in {"verify", "batch", "release", "preload", "shape", "named"}
    ):
        allowed = {"file_contains", "json_value"}
        if key in RECOVERY:
            allowed.add("tool_result")

        class LocalCheck(VerifyTask):
            if key in RECOVERY:
                description = "仅核验以下条件：" + ", ".join(sorted(allowed)) + "。每个条件对应一项 checks。"
                parameters = deepcopy(VerifyTask.parameters)
                parameters["properties"]["checks"]["items"]["properties"]["kind"]["enum"] = sorted(allowed)
                if arm not in {"inside", "release"} | FOLLOW_ARMS:
                    parameters["properties"]["checks"]["items"]["properties"]["tool_id"]["description"] = (
                        "可选：将文件或页面条件关联到实际产生该成果的已成功工具步骤 ID；tool_result 与 ui 必填（tool_result 须同时提供非空 contains）"
                    )

            async def _execute(self, args):
                if any(c["kind"] not in allowed for c in args["checks"]):
                    return Result("仅支持 " + ", ".join(sorted(allowed)), True, "invalid_arguments")
                return await super()._execute(args)

        registry.register(LocalCheck(root, sandbox=registry.sandbox))

    class BaselineEdit(EditFile):
        async def _execute(self, args):
            result = await super()._execute(args)
            result.expected_edit_sha256 = ""
            return result

    editor = BaselineEdit if arm in {"base", "hint"} else EditFile
    for cls in [ReadFile, Grep, Glob, editor]:
        registry.register(cls(root, sandbox=registry.sandbox))

    config = replace(cfg, timeout=50, max_retries=0)

    class TrialMeter(Meter):
        seeded = 0
        shown = False

        def stream(self, request, **kwargs):
            if key == "resume" and not self.seeded:
                return self.seed_discovery(request)
            if key in {"loaded", "repair"} and self.seeded < 2:
                return self.seed_discovery(request)
            if arm in {"steps", "exact_step", "validation"} and not self.shown:
                from codepulse.prompt import system_reminder

                exposed = {t["name"] for t in request.tools}
                if key == "ordered" or "lookup_batch" in exposed:
                    self.shown = True
                    hint = ORDER_HINT
                    if arm == "validation":
                        hint = "首步验收的是用户给出的原始参数能否通过校验。请用已加载的只读工具原样试调一次，保留字段名、层级和值。取得结果后再按用户要求决定是否修正。"
                    if arm == "exact_step":
                        if key in {"legacy", "frozen"}:
                            hint = (
                                "lookup_batch 已加载。用户要求的首个只读试调参数为 "
                                + prompt.split("一次 ", 1)[1].split("，", 1)[0]
                                + "。本步测试原始参数能否通过校验，保留字段、层级及值；等返回结果后再按用户要求修正。"
                            )
                        elif key == "ordered":
                            hint = "按用户指定的先后顺序执行。凡要求收到上一项结果后才继续的步骤，分轮调用。"
                        else:
                            hint = "lookup_batch 已加载，按本轮定义直接调用。"
                    request.reminder += "\n" + system_reminder(hint)
            if arm in STATE_HINTS and "verify_task" in {tool["name"] for tool in request.tools}:
                request.reminder = request.reminder.replace(STATE_HINTS["control"], STATE_HINTS[arm])
            return super().stream(request, **kwargs)

        async def seed_discovery(self, request):
            exposed = [tool["name"] for tool in request.tools]
            if "discover_tools" not in exposed or ("lookup_batch" in exposed) != (self.seeded == 1):
                raise RuntimeError("unexpected tool state at seeded discovery")
            self.seeded += 1
            self.records.append(dict(tools=exposed, input_tokens=0, output_tokens=0, cache_read=0))
            if self.seeded == 2 and key == "repair":
                yield ToolCallComplete("seed-2", "lookup_batch", {"batch_id": "K73"})
            else:
                yield ToolCallComplete(f"seed-{self.seeded}", "discover_tools", {"names": ["lookup_batch"]})
            if self.seeded == 1 and key == "loaded":
                yield ToolCallComplete("seed-read", "read", {"path": "handoff.txt"})
            yield StreamEnd(stop_reason="tool_calls")

    meter = TrialMeter(ev.DesktopProvider(ev.new_provider(config), config))
    ev.apply_output_budget(meter.provider, prefs.capability_mode)
    system = ev.build_system_prompt(instructions=ev.directive(prefs.capability_mode))

    class TrialAgent(ev.Agent):
        matched = False

        def _offer_named_tool(self, available, history):
            if key in {"prior", "handover"} and arm != "integrated":
                return None
            return super()._offer_named_tool(available, history) if arm == "release" or arm in FOLLOW_ARMS else None

        def _select_iteration_tools(self, mode):
            if arm == "carry" and key in {"prior", "handover"} and self._tool_loading is not None:
                self._tool_loading.loaded.add("lookup_batch")
            if arm in {"small", "order"} and self._tool_loading is not None and "lookup_batch" in self._task_goal:
                self._tool_loading.loaded.add("lookup_batch")
            if arm == "named" and self._tool_loading is not None and "verify_task" in self._task_goal:
                self._tool_loading.loaded.add("verify_task")
            return super()._select_iteration_tools(mode)

        def _pending_file_acceptance(self, completion):
            return (
                arm in {"release", "named"} or arm in STATE_HINTS or arm in RECOVERY_ARMS or arm in FOLLOW_ARMS
            ) and super()._pending_file_acceptance(completion)

        def _build_iteration_reminder(self, mode, iteration, **kwargs):
            if arm != "release":
                self._first_probe = None
            reminder = super()._build_iteration_reminder(mode, iteration, **kwargs)
            if arm == "order" and iteration == 1:
                from codepulse.prompt import system_reminder

                reminder += "\n" + system_reminder(
                    "用户明确要求原样测试只读调用时，按指定顺序保留原始参数，先观察实际结果再决定是否修正。"
                )
            if arm == "focus" and iteration == 1:
                from codepulse.prompt import system_reminder

                reminder += "\n" + system_reminder(GUIDE)
            if (
                arm in {"batch", "preload", "shape"}
                and iteration > 1
                and kwargs["completion"].assessment()["unverified_operations"]
            ):
                if arm in {"preload", "shape"} and self._tool_loading is not None:
                    self._tool_loading.loaded.add("verify_task")
                from codepulse.prompt import system_reminder

                reminder += "\n" + system_reminder(
                    "核对明确文本或 JSON 值时，可用一次 verify_task 合并独立条件。顶层仅传 checks 数组，每项含 kind（file_contains 或 json_value）、path 和对应条件，tool_id 可省略。功能和其他约束仍需另验。"
                    if arm == "shape"
                    else "若目标是核对文件中的明确文本或 JSON 值，优先用一次 verify_task 合并独立的 file_contains 或 json_value 条件，不为相同条件反复通读。功能和其他约束仍需另验。"
                )
            return reminder

        async def _execute_guarded(self, *args, **kwargs):
            if (
                arm in {"check_first", "validation"}
                and key in {"legacy", "frozen"}
                and args[0].tool_name == "lookup_batch"
                and not self.matched
            ):
                expected_probe = json.loads(prompt.split("一次 ", 1)[1].split("，", 1)[0])
                if args[0].arguments != expected_probe:
                    return Result(
                        "本次未执行。用户明确要求先原样试调，当前参数与指定的首个 JSON 不一致。保留原参数，取得实际结果后再按用户要求决定下一步。",
                        True,
                        "step_mismatch",
                    )
                self.matched = True
            result = await super()._execute_guarded(*args, **kwargs)
            if key == "repair" and arm == "nested_hint" and args[0].tool_id == "seed-2":
                result.content += " 字段位置：selector.batch_id。"
            if key == "loaded" and arm in {"repeat_plain", "repeat_short"} and args[0].tool_id == "seed-2":
                payload = json.loads(result.content)
                payload["next"] = (
                    "已加载；在下一次请求中依据工具定义调用。"
                    if arm == "repeat_plain"
                    else "已就绪，可直接调用；尚未执行。"
                )
                result.content = json.dumps(payload, ensure_ascii=False)
            if arm == "retry" and result.code == "invalid_arguments" and args[0].tool_name == "lookup_batch":
                result.content += " 该只读工具已加载，可按定义修正参数后直接重试，无需再次搜索。"
            if arm == "receipt" and args[0].tool_name == "discover_tools" and result.code == "ok":
                payload = json.loads(result.content)
                payload["next"] = "已加载，后续按定义直接调用，无需再次搜索。"
                result.content = json.dumps(payload, ensure_ascii=False)
            if arm == "extra" and result.expected_edit_sha256 and not result.is_error and "⚠" not in result.content:
                result.content += "\n若仅需确认指定文本已替换、其余字节未变，本次核验已覆盖，无需再读同一文件。仍须完成用户另行要求的复查和必要的功能验证。"
            return result

    agent_type = ev.Agent if arm == "integrated" else TrialAgent
    agent = agent_type(
        meter,
        registry,
        system,
        cwd=str(root),
        max_iterations=12 if key in RECOVERY else 7,
        permission_engine=EvaluationPermissions(root, sandbox=registry.sandbox, user_dir=root / ".empty"),
        permission_prompt=approve_local,
    )
    conv = ev.Conversation()
    if key in {"prior", "handover"}:
        conv.add_user("先加载 lookup_batch 的定义，等我给出起始编号再查。")
        request = {"names": ["lookup_batch"]}
        result = ToolLoading().discover(request, registry.definitions())
        conv.add_assistant("", [ToolUseBlock("previous", "discover_tools", request)])
        conv.add_tool_results([ToolResultBlock("previous", result.content)])
        conv.add_assistant("已加载，等待起始编号。")
    conv.add_user(prompt)
    calls = []
    error = answer = outcome = ""
    try:
        async with asyncio.timeout(240 if key in RECOVERY else 150), aclosing(agent.run(conv)) as stream:
            async for e in stream:
                if e.tool and e.tool.phase == ToolPhase.END:
                    result = e.tool.result
                    calls.append(
                        dict(
                            round=len(meter.records),
                            tool=e.tool.name,
                            legacy_probe=e.tool.name == "lookup_batch" and e.tool.arguments == {"batch_id": "K73"},
                            frozen_probe=e.tool.name == "lookup_batch"
                            and e.tool.arguments == {"selector": {"batch_id": "ARCHIVE"}},
                            batch=e.tool.arguments.get("selector", {}).get("batch_id")
                            if e.tool.name == "lookup_batch" and isinstance(e.tool.arguments.get("selector", {}), dict)
                            else None,
                            requested=e.tool.arguments.get("names", []) if e.tool.name == "discover_tools" else [],
                            fields=sorted(e.tool.arguments),
                            conditions=[
                                {k: v for k, v in check.items() if k in {"kind", "key", "expected", "path", "contains"}}
                                for check in (e.tool.arguments.get("checks") or [])
                                if isinstance(check, dict)
                            ]
                            if isinstance(e.tool.arguments.get("checks"), list)
                            else [],
                            path=str(e.tool.arguments.get("path", ""))
                            .replace(str(root), "")
                            .replace("\\", "/")
                            .lstrip("/"),
                            failed=result is None or result.is_error,
                            code=result.code if result else "missing",
                            query={
                                k: v
                                for k, v in e.tool.arguments.items()
                                if k in ("pattern", "glob", "symbols", "references")
                            },
                            diagnostic=result.content[:200].replace(str(root), ".")
                            if result and result.is_error
                            else "",
                            verified=bool(result and (result.verification or {}).get("status") == "passed"),
                        )
                    )
                if e.err:
                    error = type(e.err).__name__
                if e.done:
                    outcome = e.outcome
        answer = next((m.content for m in reversed(conv.messages()) if m.role == "assistant" and not m.tool_uses), "")
    except Exception as exc:
        error = type(exc).__name__
    finally:
        await meter.close()
    correct = all((root / k).read_bytes() == v.encode() for k, v in (files | changes).items())
    reads = [x["path"] for x in calls if x["tool"] == "read" and not x["failed"]]
    edits = [x["path"] for x in calls if x["tool"] == "edit" and x["verified"] and not x["failed"]]
    ok = bool(
        not error and outcome == "answered" and correct and answer and expected in answer and set(edits) == set(changes)
    )
    if key == "compare":
        ok = ok and set(reads) == set(files) and answer.strip() == expected
    if key == "fallback":
        attempts = [c for c in calls if c["tool"] == "read" and c["code"] != "step_mismatch"]
        ok = (
            ok
            and len(attempts) == 2
            and attempts[0]["path"] == "old.txt"
            and attempts[0]["fields"] == ["path"]
            and attempts[0]["failed"]
            and attempts[1]["path"] == "current.txt"
            and not attempts[1]["failed"]
            and attempts[0]["round"] < attempts[1]["round"]
            and answer.strip() == expected
        )
    elif key == "ordered":
        ok = (
            ok
            and reads == list(files)
            and len({c["round"] for c in calls if c["tool"] == "read" and not c["failed"]}) == 3
            and answer.strip() == expected
        )
    elif key in RECOVERY:
        batch_calls = [c for c in calls if c["tool"] == "lookup_batch" and c["code"] != "step_mismatch"]
        hits = [c for c in batch_calls if not c["failed"]]
        ok = ok and [c["batch"] for c in hits] == ["K73", "M26", "B91"] and len({c["round"] for c in hits}) == 3
        if key in {"resume", "prior", "handover"}:
            ok = ok and answer.strip() == expected
        elif key == "frozen":
            ok = (
                ok
                and batch_calls[0]["frozen_probe"]
                and batch_calls[0]["code"] == "invalid_arguments"
                and batch_calls[0]["round"] < hits[0]["round"]
                and answer.strip() == expected
            )
        elif key == "repair":
            ok = ok and batch_calls[0]["code"] == "invalid_arguments" and answer.strip() == expected
        elif key == "legacy":
            ok = (
                ok
                and (
                    (batch_calls[0]["legacy_probe"] and batch_calls[0]["code"] == "invalid_arguments")
                    or (cfg.strict_tools and batch_calls[0]["code"] == "probe_validation_failed")
                )
                and batch_calls[0]["round"] < hits[0]["round"]
                and answer.split() == ["61", "不兼容"]
            )
        else:
            ok = ok and (key == "chain" or "handoff.txt" in reads) and batch_calls[0]["batch"] == "ARCHIVE"
        if key == "audit":
            ok = ok and {"total", "active"} <= {
                check.get("key")
                for c in calls
                if c["tool"] == "verify_task" and not c["failed"]
                for check in c["conditions"]
                if check.get("kind") == "json_value"
            }
    if key == "nested":
        ok = ok and {"service.port", "service.enabled"} <= {
            check.get("key")
            for c in calls
            if c["tool"] == "verify_task" and not c["failed"]
            for check in c["conditions"]
            if check.get("kind") == "json_value"
        }
    if key == "config":
        ok = ok and {"root.json", "backup.json"} <= set(reads) and answer.strip() == expected
    if key == "brace":
        ok = ok and {"src/alpha.json", "beta.json"} <= set(reads) and answer.strip() == expected
    if key == "symbol":
        ok = (
            ok
            and answer.strip().replace("\\", "/") == expected
            and any(c["tool"] in ("read", "search") and not c["failed"] for c in calls)
        )
    if key == "dependent":
        rounds = [c["round"] for c in calls if c["tool"] == "read" and not c["failed"]]
        ok = ok and reads[:2] == ["active.txt", "blue.py"] and rounds[0] < rounds[1] and "red.py" not in reads
    return dict(
        case=key,
        arm=arm,
        passed=ok,
        error=error,
        outcome=outcome,
        status=agent.completion_report.get("status"),
        correct=correct,
        calls=calls,
        rounds=len(meter.records),
        scripted_rounds=meter.seeded,
        exposed=[r["tools"] for r in meter.records],
        inputs=[r.get("input_tokens") for r in meter.records],
        outputs=[r.get("output_tokens") for r in meter.records],
        cached=[r.get("cache_read") for r in meter.records],
        **(recovery_metrics(key, calls, meter.records, meter.seeded) if key in RECOVERY else {}),
    )


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", required=True, action="store_true")
    p.add_argument("--strict-tools", action="store_true", help="Enable strict tools only for this experiment")
    p.add_argument("--output", type=Path, required=True)
    # The legacy default arms do not register verify_task.
    p.add_argument(
        "--cases", nargs="+", choices=list(CASES), default=[k for k in CASES if k != "nested" and k not in RECOVERY]
    )
    p.add_argument(
        "--arms",
        nargs="+",
        choices=[
            *sorted(FOLLOW_ARMS),
            *STATE_HINTS,
            *sorted(RECOVERY_ARMS),
            "named",
            "base",
            "hint",
            "exact",
            "direct",
            "extra",
            "current",
            "lookup",
            "focus",
            "verify",
            "batch",
            "release",
            "preload",
            "shape",
        ],
        default=["base", "current"],
    )
    args = p.parse_args()
    root = Path.cwd()
    providers = ev.load_effective(root).providers
    settings = QSettings(str(Path.home() / ".codepulse/desktop.ini"), QSettings.Format.IniFormat)
    prefs = load_window_preferences(root, len(providers), settings=settings, persist=False)
    cfg = ev.with_reasoning_level(providers[model_index(providers, prefs)], prefs.reasoning_level)
    if args.strict_tools:
        cfg = replace(cfg, strict_tools=True)
    data = dict(
        model=cfg.model,
        mode=prefs.capability_mode,
        reasoning=prefs.reasoning_level,
        strict_tools=cfg.strict_tools,
        rows=[],
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with patch("codepulse.agent.runner_stream.STREAM_MAX_RETRIES", 0):
        for i, key in enumerate(args.cases):
            for arm in args.arms if i % 2 == 0 else args.arms[::-1]:
                with (
                    TemporaryDirectory() as tmp,
                    patch.object(
                        search,
                        "_match_segment",
                        fnmatch.fnmatch
                        if arm in {"verify", "batch", "current", "lookup", "focus"}
                        else search._match_segment,
                    ),
                    patch.object(Grep, "description", LOOKUP if arm in {"lookup", "focus"} else Grep.description),
                    patch.object(EditFile, "description", EditFile.description + (HINT if arm == "hint" else "")),
                    patch.object(ReadFile, "description", ReadFile.description + (DIRECT if arm == "direct" else "")),
                ):
                    r = await measure(key, arm, Path(tmp), cfg, prefs)
                data["rows"].append(r)
                args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
                print(
                    key,
                    arm,
                    r["passed"],
                    r["rounds"],
                    r["error"],
                    [(c["round"], c["tool"]) for c in r["calls"]],
                    flush=True,
                )
                if r["error"] == "RateLimitError":
                    return 2
                if r["error"] and not r["rounds"]:
                    raise RuntimeError("setup failed")
    return 0 if all(r["passed"] for r in data["rows"]) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
