"""Live paired prefix trials with isolated real reads. No external tool execution."""

import argparse
import asyncio
import json
import time
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import QSettings
from codepulse.desktop.chat.desktop_model_selection import model_index
from codepulse.desktop.shell.desktop_loop import _desktop_tool_loading
from codepulse.desktop.shell.desktop_panels import load_window_preferences
from codepulse.prompt import render_capabilities
from codepulse.prompt.projection import render_tool_guidance
import eval_reply_style as ev
from eval_tool_policy import Trial

CASES = {
    "warm": ("不用工具，只输出 19 加 32 的结果。", "51"),
    "budget": ("不用工具，甲每月72元另收200元安装费，乙每月85元免安装费。第一年选便宜的要付多少元？只答数字。", "1020"),
    "rate": ("不用工具。延迟从250毫秒降到200毫秒，降幅百分之几？只答数字，不加百分号。", "20"),
    "file": ("读取 memo.txt，只答项目代号。", "QX-710"),
    "logic": ("不用工具。5个箱子每箱12件，坏了7件，再补货8件。只输出可用件数。", "61"),
    "combine": ("读取 memo.txt，按已付金额扣除退款。只答剩余元数。", "372"),
    "ratio": ("不用工具，两个组分别完成30/100、9/10，等权平均是百分之几？只答数字。", "60"),
}


HOLDOUT = {
    "warm": ("不用工具，只输出 52 减 13 的结果。", "39"),
    "fraction": ("不用工具，90位顾客里27位复购，复购率百分之几？只输出整数，不加符号。", "30"),
    "refund": ("读取 memo.txt，退款后还剩多少元？只输出整数，不带单位。", "372"),
    "units": ("不用工具，原价120元打八折后再减10元。只输出最终金额的整数，不加单位。", "86"),
    "tag": ("读取 memo.txt，只输出项目代号末尾的三位数字。", "710"),
    "average": ("不用工具，甲有20人平均10分，乙有30人平均20分。只输出合并平均分的整数，不带单位。", "16"),
    "logic2": ("不用工具，按每车最多9箱算，装运46箱至少要几车？只输出整数。", "6"),
}


class Meter:
    def __init__(self, provider):
        self.provider = provider
        self.rows = []

    def __getattr__(self, name):
        return getattr(self.provider, name)

    async def stream(self, request, **kwargs):
        start = time.perf_counter()
        row = dict(tools=len(request.tools), prefix_chars=len(request.system.stable))
        self.rows.append(row)
        async with aclosing(self.provider.stream(request, **kwargs)) as events:
            async for event in events:
                if isinstance(event, ev.TextDelta) and event.text and "text" not in row:
                    row["text"] = round(time.perf_counter() - start, 3)
                if isinstance(event, ev.StreamEnd):
                    row.update(
                        inputs=event.input_tokens,
                        outputs=event.output_tokens,
                        hit=event.cache_read,
                        write=event.cache_write,
                        measured=event.usage_available and event.cache_read_available,
                    )
                yield event


class Comparison(Trial):
    async def _build_system_and_trace(self, **kwargs):
        if self.arm != "current":
            self.provider.cache_guided_instructions = False
        env, stable, text = await super()._build_system_and_trace(**kwargs)
        if self.arm in ("base", "current") or kwargs["final_round"]:
            return env, stable, text
        names = kwargs["exposed"]
        guidance = render_tool_guidance(names)
        caps = render_capabilities(names, model_capabilities=self.provider.capabilities)
        directory = kwargs["tool_directory"]
        suffix = "\n\n" + guidance + ("\n\n" + directory if directory else "") + "\n\n" + caps
        assert text.endswith(suffix)
        text = text[: -len(suffix)]
        stable += "\n\n" + guidance
        if self.arm == "caps":
            stable += "\n\n" + caps
        if directory:
            text += "\n\n" + directory
        if self.arm == "guide":
            text += "\n\n" + caps
        return env, stable, text


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", required=True, action="store_true")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--holdout", action="store_true")
    p.add_argument("--arms", nargs="+", choices=["base", "guide", "caps", "current"], default=["base", "current"])
    args = p.parse_args()
    if len(set(args.arms)) != len(args.arms):
        p.error("Each layout can appear only once per comparison.")
    root = Path.cwd()
    providers = ev.load_effective(root).providers
    settings = QSettings(str(Path.home() / ".codepulse/desktop.ini"), QSettings.Format.IniFormat)
    prefs = load_window_preferences(root, len(providers), settings=settings, persist=False)
    cfg = replace(
        ev.with_reasoning_level(providers[model_index(providers, prefs)], prefs.reasoning_level),
        timeout=45,
        max_retries=0,
    )
    if cfg.protocol != "openai-compat":
        p.error("This comparison uses inclusive openai-compat prompt token accounting.")
    output = dict(
        model=cfg.model,
        protocol=cfg.protocol,
        reasoning=prefs.reasoning_level,
        mode=prefs.capability_mode,
        holdout=args.holdout,
        rows=[],
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as tmp, patch("codepulse.agent.runner_stream.STREAM_MAX_RETRIES", 0):
        folder = Path(tmp)
        (folder / "memo.txt").write_text("项目代号 QX-710，已付 421 元，退款 49 元。", encoding="utf8")
        provider = ev.DesktopProvider(ev.new_provider(cfg), cfg)
        ev.apply_output_budget(provider, prefs.capability_mode)
        try:
            for i, (key, (prompt, expected)) in enumerate((HOLDOUT if args.holdout else CASES).items()):
                offset = i % len(args.arms)
                for arm in args.arms[offset:] + args.arms[:offset]:
                    registry, backend = ev.evaluation_registry(folder, prefs, "desktop")
                    meter = Meter(provider)
                    agent = Comparison(
                        meter,
                        registry,
                        ev.build_system_prompt(instructions=ev.directive(prefs.capability_mode)),
                        cwd=tmp,
                        max_iterations=4,
                        tool_loading=_desktop_tool_loading(registry, meter),
                        permission_engine=ev.PermissionEngine(folder, user_dir=folder / "empty"),
                    )
                    agent.root, agent.key, agent.calls, agent.invalid, agent.arm = folder.resolve(), key, [], [], arm
                    conv = ev.Conversation()
                    conv.add_user(prompt)
                    timings = []
                    answer = error = ""
                    try:
                        async with asyncio.timeout(70):
                            answer, _ = await ev.run_turn(agent, conv, timings)
                    except Exception as exc:
                        error = type(exc).__name__
                    finally:
                        await backend.close()
                    ok = (
                        not error
                        and not agent.invalid
                        and agent.calls == (["read"] if key in ("file", "combine", "refund", "tag") else [])
                        and answer.strip() == expected
                    )
                    row = dict(
                        case=key,
                        arm=arm,
                        answer=answer,
                        error=error,
                        passed=ok,
                        calls=agent.calls,
                        visible=round(timings[0]["first_visible_seconds"] or 0, 3),
                        requests=meter.rows,
                    )
                    output["rows"].append(row)
                    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf8")
                    print(
                        key,
                        arm,
                        ok,
                        error,
                        row["visible"],
                        [(r.get("inputs"), r.get("hit")) for r in meter.rows],
                        flush=True,
                    )
                    if error and not meter.rows:
                        raise RuntimeError("Setup failed")
        finally:
            await provider.close()
    return 0 if all(r["passed"] for r in output["rows"]) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
