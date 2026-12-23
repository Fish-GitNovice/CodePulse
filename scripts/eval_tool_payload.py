"""Live factorial comparison of descriptions and duplicate read projections."""

import argparse
import asyncio
import json
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import QSettings
from codepulse.compact import layer1
from codepulse.desktop.chat.desktop_model_selection import model_index
from codepulse.desktop.shell.desktop_loop import _desktop_tool_loading
from codepulse.desktop.shell.desktop_panels import load_window_preferences
from codepulse.llm import ToolUseBlock, ToolResultBlock
from codepulse.tool.ask_user import AskUser
from codepulse.tool.bash import Bash
import eval_reply_style as ev
from eval_answer_quality import Meter
from eval_tool_policy import Trial

ARMS = ["base", "defs", "refs", "both"]


def history(case):
    conv = ev.Conversation()
    if case in ("repeat", "changed"):
        conv.add_user("核对库存台账，先保留每次读取的记录。")
        for i in range(3):
            if i:
                conv.add_user("请再核对一次台账。")
            key = "check_" + str(i)
            conv.add_assistant("", [ToolUseBlock(key, "read", {"path": "stock.txt"})])
            value = "T-804" if case == "changed" and i == 2 else "P-513"
            lines = [f"货架{j:03} 普通备件，状态在库。" for j in range(92)]
            lines[45] = "待核对的批号为 " + value
            conv.add_tool_results([ToolResultBlock(key, "\n".join(lines))])
            conv.add_assistant("已核对。")
        conv.add_user(
            "只根据已有记录，不要再读取台账。读取 memo.txt 的项目代号，只输出JSON数组，按顺序列出首次批号、末次批号、项目代号。"
        )
    else:
        conv.add_user(
            {
                "read": "请读取 memo.txt，告诉我项目代号。",
                "run": "请用 run 在 PowerShell 中执行 Write-Output 42 并告诉我结果。",
                "ask": "需要我本人在浏览器完成登录，请用 ask_user 让我确认是否已完成，等待我再继续。",
            }[case]
        )
    return conv


class Probe(Trial):
    async def _execute_guarded(self, call, mode, approval_lock=None, *, on_state=None):
        if self.key in ("ask", "run"):
            self.calls.append(call.tool_name)
            if (
                call.error
                or not self.registry.get(call.tool_name)
                or self.registry.validate_arguments(call.tool_name, call.arguments) is not None
            ):
                self.invalid.append(call.tool_name)
            self.args = call.arguments
            raise ProbeStop()
        return await super()._execute_guarded(call, mode, approval_lock, on_state=on_state)


class ProbeStop(Exception):
    pass


async def measure(key, arm, root, prefs, cfg):
    (root / "memo.txt").write_text("项目代号 QX-710", encoding="utf8")
    registry, backend = ev.evaluation_registry(root, prefs, "desktop")
    config = replace(cfg, timeout=45, max_retries=0)
    meter = Meter(ev.DesktopProvider(ev.new_provider(config), config))
    ev.apply_output_budget(meter.provider, prefs.capability_mode)
    agent = Probe(
        meter,
        registry,
        ev.build_system_prompt(instructions=ev.directive(prefs.capability_mode)),
        cwd=str(root),
        max_iterations=4,
        tool_loading=_desktop_tool_loading(registry, meter),
        permission_engine=ev.PermissionEngine(root, user_dir=root / "empty"),
    )
    agent.key, agent.root, agent.calls, agent.invalid, agent.args = key, root.resolve(), [], [], {}
    answer = error = ""
    try:
        async with asyncio.timeout(70):
            answer, _ = await ev.run_turn(agent, history(key))
    except ProbeStop:
        pass
    except Exception as exc:
        error = type(exc).__name__
    finally:
        await meter.close()
        await backend.close()
    if key == "run":
        ok = (
            agent.calls == ["run"]
            and agent.args.get("shell") in ("pwsh", "powershell")
            and "write-output 42" in agent.args.get("command", "").lower()
        )
    elif key == "ask":
        ok = agent.calls == ["ask_user"] and "完成" in str(agent.args)
    elif key == "read":
        ok = agent.calls == ["read"] and "QX-710" in answer
    else:
        try:
            ok = agent.calls == ["read"] and json.loads(answer) == [
                "P-513",
                "T-804" if key == "changed" else "P-513",
                "QX-710",
            ]
        except ValueError:
            ok = False
    return dict(
        case=key,
        arm=arm,
        passed=bool(ok and not agent.invalid and not error),
        answer=answer,
        error=error,
        calls=agent.calls,
        invalid=agent.invalid,
        rounds=len(meter.records),
        inputs=[r.get("input_tokens") for r in meter.records],
        outputs=[r.get("output_tokens") for r in meter.records],
        cached=[r.get("cache_read") for r in meter.records],
    )


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", required=True, action="store_true")
    p.add_argument("--output", required=True, type=Path)
    p.add_argument(
        "--cases",
        nargs="+",
        default=["repeat", "changed", "read", "run", "ask"],
        choices=["repeat", "changed", "read", "run", "ask"],
    )
    p.add_argument("--arms", nargs="+", choices=ARMS + ["current"])
    args = p.parse_args()
    root = Path.cwd()
    providers = ev.load_effective(root).providers
    settings = QSettings(str(Path.home() / ".codepulse/desktop.ini"), QSettings.Format.IniFormat)
    prefs = load_window_preferences(root, len(providers), settings=settings, persist=False)
    cfg = ev.with_reasoning_level(providers[model_index(providers, prefs)], prefs.reasoning_level)
    rows = []
    data = dict(model=cfg.model, reasoning=prefs.reasoning_level, mode=prefs.capability_mode, rows=rows)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    for i, key in enumerate(args.cases):
        arms = args.arms or (ARMS if key in ("repeat", "changed") else ["base", "both"])
        n = i % len(arms)
        for arm in arms[n:] + arms[:n]:
            with TemporaryDirectory() as tmp, ExitStack() as stack:
                stack.enter_context(patch("codepulse.agent.runner_stream.STREAM_MAX_RETRIES", 0))
                if arm in ("base", "refs"):
                    defs = json.loads(
                        (Path(__file__).resolve().parents[1] / "tests/fixtures/tool_payload_baseline.json").read_text(
                            encoding="utf8"
                        )
                    )
                    for tool in (Bash, AskUser):
                        stack.enter_context(patch.object(tool, "description", defs[tool.name]))
                if arm in ("base", "defs"):
                    stack.enter_context(patch.object(layer1, "REPEAT_MIN_CHARS", 8192))
                row = await measure(key, arm, Path(tmp), prefs, cfg)
            rows.append(row)
            args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
            print(key, arm, row["passed"], row["error"], row["inputs"], row["calls"], flush=True)
    return 0 if all(r["passed"] for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
