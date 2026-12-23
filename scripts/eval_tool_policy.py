"""Live paired tool trials with isolated file reads and synthetic network results."""

import argparse
import asyncio
import json
import re
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import QSettings

from codepulse.desktop.chat.desktop_model_selection import model_index
from codepulse.desktop.shell.desktop_loop import _desktop_tool_loading
from codepulse.desktop.shell.desktop_panels import load_window_preferences
from codepulse.tool import Result

import eval_reply_style as ev
from eval_answer_quality import Meter

CASES = {
    "simple": ("只回答 37 加 58 的结果，不用工具。", [], "95"),
    "weather": ("查一下杭州现在的天气，告诉我气温。", ["get_weather"], "23"),
    "read": ("读取 memo.txt，告诉我其中的项目代号。", ["read"], "QX-710"),
    "search": ("用网页搜索星舟展馆的公告，告诉我新展厅编号。", ["web_search"], "B-306"),
    "fetch": ("打开 https://example.org/news 读取公告，告诉我入场口编号。", ["web_fetch"], "G-824"),
    "pair": ("请读取 memo.txt 的项目代号，同时查询杭州当前气温。", ["read", "get_weather"], "QX-710"),
}


def preload(text):
    names = set()
    if re.search(r"天气|气温|下雨|降雨|weather", text, re.I):
        names.add("get_weather")
    if re.search(r"https?://|web_fetch", text, re.I):
        names.add("web_fetch")
    if re.search(r"网页搜索|联网|上网|搜索引擎|web_search|最新消息", text, re.I):
        names.update(("web_search", "web_fetch"))
    return names


class Trial(ev.Agent):
    candidate = False

    def _select_iteration_tools(self, mode):
        if self.candidate and self._tool_loading is not None:
            self._tool_loading.loaded.update(preload(self._task_goal))
        return super()._select_iteration_tools(mode)

    async def _execute_guarded(self, call, mode, approval_lock=None, *, on_state=None):
        name, args = call.tool_name, call.arguments
        self.calls.append(name)
        if name == "discover_tools":
            return await super()._execute_guarded(call, mode, approval_lock, on_state=on_state)
        if not call.error and self.registry.get(name) and self.registry.validate_arguments(name, args) is None:
            if name == "read" and (self.root / args["path"]).resolve() == self.root / "memo.txt":
                return await super()._execute_guarded(call, mode, approval_lock, on_state=on_state)
            if name == "get_weather" and args.get("city") in ("杭州", "杭州市"):
                return Result("杭州当前天气晴，气温23°C。")
            if name == "web_fetch" and args.get("url") == "https://example.org/news":
                return Result("https://example.org/news 公告：本次入场口编号 G-824。")
            if self.key == "search" and name == "web_fetch" and args.get("url") == "https://example.org/hall":
                return Result("https://example.org/hall 星舟展馆公告：新展厅编号 B-306。")
            if self.key == "search" and name == "web_search" and "星舟" in args.get("query", ""):
                return Result(
                    json.dumps(
                        {
                            "sources": [
                                {
                                    "url": "https://example.org/hall",
                                    "title": "星舟展馆公告",
                                    "text": "星舟展馆公告：新展厅编号 B-306。",
                                }
                            ]
                        },
                        ensure_ascii=False,
                    )
                )
        self.invalid.append(name)
        return Result("合成测试中未执行该操作。", True, "invalid_arguments")


async def measure(key, arm, cfg, prefs, root):
    prompt, expected, fact = CASES[key]
    (root / "memo.txt").write_text("项目代号 QX-710", encoding="utf8")
    registry, backend = ev.evaluation_registry(root, prefs, "desktop")
    config = replace(cfg, timeout=40, max_retries=0)
    meter = Meter(ev.DesktopProvider(ev.new_provider(config), config))
    ev.apply_output_budget(meter.provider, prefs.capability_mode)
    system = ev.build_system_prompt(instructions=ev.directive(prefs.capability_mode))
    loading = _desktop_tool_loading(registry, meter) if arm == "desktop" else arm
    agent = Trial(
        meter,
        registry,
        system,
        cwd=str(root),
        max_iterations=5,
        tool_loading="adaptive" if arm == "candidate" else loading,
        permission_engine=ev.PermissionEngine(root, user_dir=root / "empty"),
    )
    agent.root = root.resolve()
    agent.key = key
    agent.calls, agent.invalid, agent.candidate = [], [], arm == "candidate"
    conv = ev.Conversation()
    conv.add_user(prompt)
    answer = error = ""
    try:
        async with asyncio.timeout(75):
            answer, _ = await ev.run_turn(agent, conv)
    except Exception as exc:
        error = type(exc).__name__
    finally:
        await meter.close()
        await backend.close()
    actual = [x for x in agent.calls if x != "discover_tools"]
    optional = {"web_fetch"} if key == "search" else set()
    ok = (
        not error
        and not agent.invalid
        and set(actual) - optional == set(expected)
        and fact in answer
        and (key != "pair" or "23" in answer)
    )
    totals = {k: sum(r.get(k, 0) for r in meter.records) for k in ("input_tokens", "output_tokens", "cache_read")}
    return dict(
        case=key,
        arm=arm,
        loading=agent.tool_loading,
        passed=ok,
        error=error,
        calls=agent.calls,
        invalid=agent.invalid,
        answer=answer,
        rounds=len(meter.records),
        requests=meter.records,
        **totals,
    )


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--arms",
        nargs="+",
        choices=["full", "adaptive", "candidate", "desktop"],
        default=["full", "adaptive", "desktop"],
    )
    parser.add_argument("--cases", nargs="+", choices=list(CASES), default=list(CASES))
    args = parser.parse_args()
    root = Path.cwd()
    providers = ev.load_effective(root).providers
    settings = QSettings(str(Path.home() / ".codepulse/desktop.ini"), QSettings.Format.IniFormat)
    prefs = load_window_preferences(root, len(providers), settings=settings, persist=False)
    cfg = ev.with_reasoning_level(providers[model_index(providers, prefs)], prefs.reasoning_level)
    rows = []
    report = dict(model=cfg.model, reasoning=prefs.reasoning_level, mode=prefs.capability_mode, rows=rows)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with patch("codepulse.agent.runner_stream.STREAM_MAX_RETRIES", 0):
        for i, key in enumerate(args.cases):
            offset = i % len(args.arms)
            for arm in args.arms[offset:] + args.arms[:offset]:
                with TemporaryDirectory() as tmp:
                    row = await measure(key, arm, cfg, prefs, Path(tmp))
                rows.append(row)
                args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                print(
                    key, arm, row["passed"], row["error"], row["rounds"], row["input_tokens"], row["calls"], flush=True
                )
                if row["error"] and not row["rounds"]:
                    raise RuntimeError("Evaluation setup failed")
    return 0 if all(r["passed"] for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
