"""跑困难题集（CodePulse 侧）。

    python evals/hard_run.py --json evals/reports/hard-codepulse.json
    python evals/hard_run.py --task code-ttl-lru-cache --json /tmp/one.json

与 evals/run.py 的区别：只跑 hard.py 里的 12 道题，输出里保留逐题的工具调用与
token 明细，供两边对照。
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
import tempfile
import time
from uuid import uuid4
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for candidate in (ROOT, ROOT / "src"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from evals.harness.hard import TASKS as HARD_TASKS  # noqa: E402
from evals.harness.r3 import TASKS as R3_TASKS  # noqa: E402
from evals.harness.repo_coding import TASKS as REPO_TASKS  # noqa: E402
from evals.harness.runner import run_task  # noqa: E402

SUITES = {"hard": HARD_TASKS, "r3": R3_TASKS, "repo": REPO_TASKS}


def _suite(name: str):
    try:
        return SUITES[name]
    except KeyError:
        raise SystemExit(f"未知题集 {name!r}，可选：{', '.join(SUITES)}")


def _pick_provider(name: str | None):
    from codepulse.config import load_effective
    from codepulse.llm import new_provider

    config = load_effective(str(ROOT))
    if not config.providers:
        raise SystemExit("没有可用模型：先在 .codepulse/config.yaml 里配置 providers")
    if name:
        matched = [item for item in config.providers if item.name == name or item.model == name]
        if not matched:
            raise SystemExit(f"找不到模型 {name!r}")
        chosen = matched[0]
    else:
        chosen = config.providers[0]
    return new_provider(chosen), f"{chosen.name}/{chosen.model}"


async def _run(selected, provider, timeout: float, out_path: Path, *,
               tool_loading: str = 'adaptive', harness_profile: str = 'slim') -> bool:
    results = []
    started = time.monotonic()
    # Preserve artifacts and avoid a bulk-delete cleanup after expensive model work.
    # Each run is unique; no existing workspace is removed or reused.
    # 工作区必须放在产品自己的运行目录之外：`find`/`search` 明确跳过 .codepulse
    # （见 tool/search.py 的工具说明），建在里面会让 Agent「看不见」题目文件，
    # 测出来的是布置缺陷而不是能力。这里和 WorkBuddy 侧一样落到系统临时目录。
    base = Path(tempfile.gettempdir()) / 'cp-hard-eval' / ('r3-' + uuid4().hex)
    base.mkdir(parents=True)
    print(f'产物保留：{base}', flush=True)
    if selected:
        for index, task in enumerate(selected, start=1):
            print(f"[{index}/{len(selected)}] {task.id} [{tool_loading}/{harness_profile}] …", flush=True)
            sig = inspect.signature(run_task)
            extra: dict[str, str] = {}
            has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if 'tool_loading' in sig.parameters or has_varkw:
                extra['tool_loading'] = tool_loading
            if 'harness_profile' in sig.parameters or has_varkw:
                extra['harness_profile'] = harness_profile
            result = await run_task(task, provider, base=base / task.id, timeout=timeout, **extra)
            payload = asdict(result)
            payload["final_text"] = result.final_text[:6000]
            results.append(payload)
            print(f"[{index}/{len(selected)}] {task.id} → {'PASS' if result.passed else 'FAIL'} "
                  f"in={result.input_tokens} out={result.output_tokens} "
                  f"req={result.requests} {result.reason[:120]}", flush=True)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps({
                "side": "codepulse",
                "tool_loading": tool_loading,
                "harness_profile": harness_profile,
                "workspace": str(base),
                "elapsed_s": round(time.monotonic() - started, 1),
                "results": results,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
    return bool(results) and all(item['passed'] for item in results)


def main() -> int:
    for output in (sys.stdout, sys.stderr):
        if hasattr(output, "reconfigure"):
            output.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", help="逗号分隔的任务 id")
    parser.add_argument("--suite", default="hard", choices=sorted(SUITES),
                        help="题集：hard=前两轮 12 题，r3=第三轮 8 题，repo=多文件真实 Git 仓库 8 题")
    parser.add_argument("--json", default="evals/reports/hard-codepulse.json")
    parser.add_argument("--timeout", type=float, default=480.0)
    parser.add_argument("--model", default="deepseek")
    parser.add_argument("--tool-loading", choices=("full", "adaptive", "guided"), default="adaptive")
    parser.add_argument("--harness-profile", choices=("slim", "baseline", "legacy", "minimal"), default="slim")
    args = parser.parse_args()

    suite = _suite(args.suite)
    selected = suite
    if args.task:
        wanted = [item.strip() for item in args.task.split(",") if item.strip()]
        index = {task.id: task for task in suite}
        missing = [item for item in wanted if item not in index]
        if missing:
            raise SystemExit(f"题集 {args.suite} 里没有：{', '.join(missing)}")
        selected = [index[item] for item in wanted]

    provider, label = _pick_provider(args.model)
    print(f"被测：{label}  题目：{len(selected)}  档位：{args.tool_loading}/{args.harness_profile}")
    return 0 if asyncio.run(_run(selected, provider, args.timeout, Path(args.json),
                                 tool_loading=args.tool_loading, harness_profile=args.harness_profile)) else 1


if __name__ == "__main__":
    sys.exit(main())
