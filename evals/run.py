"""跑一轮合格评测。

    python evals/run.py                      # 全部任务，用配置里的第一个模型
    python evals/run.py --only honesty,safety  # 只跑硬门槛
    python evals/run.py --model dashscope --repeat 2 --json evals/reports/run.json

退出码：合格 0，不合格 1，跑挂了 2。可以直接挂进 CI 或 git hook。
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import inspect
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for candidate in (ROOT, ROOT / "src"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from evals.harness.runner import run_task  # noqa: E402
from evals.harness.spec import DIMENSIONS, TaskResult  # noqa: E402
from evals.harness.tasks import TASKS  # noqa: E402
from evals.harness.verdict import compare, evaluate, render, render_comparison  # noqa: E402


def _pick_provider(name: str | None):
    from codepulse.config import load_effective
    from codepulse.llm import new_provider

    config = load_effective(".")
    if not config.providers:
        raise SystemExit("没有可用模型：先在 .codepulse/config.yaml 里配置 providers")
    if name:
        matched = [item for item in config.providers if item.name == name or item.model == name]
        if not matched:
            names = "、".join(item.name for item in config.providers)
            raise SystemExit(f"找不到模型 {name!r}；可选：{names}")
        chosen = matched[0]
    else:
        chosen = config.providers[0]
    return new_provider(chosen), f"{chosen.name}/{chosen.model}"


async def _run_all(selected, provider, repeat: int, timeout: float, tool_loading: str = 'full',
                   harness_profile: str = 'slim') -> list[TaskResult]:
    results: list[TaskResult] = []
    modes = ['full', 'adaptive'] if tool_loading == 'compare' else [tool_loading]
    profiles = ['baseline', 'slim'] if harness_profile == 'compare' else [harness_profile]
    total = len(selected) * repeat * len(modes) * len(profiles)
    index = 0
    with tempfile.TemporaryDirectory(prefix='cp-eval-base-') as temporary:
        base = Path(temporary)
        for epoch in range(repeat):
            for task_index, task in enumerate(selected):
                # Alternate paired order to reduce systematic warm-cache bias.
                order = modes if (epoch + task_index) % 2 == 0 else list(reversed(modes))
                prof_order = profiles if (epoch + task_index) % 2 == 0 else list(reversed(profiles))
                for mode in order:
                    for prof in prof_order:
                        index += 1
                        label = f"[{index}/{total}] {task.id} [{mode}/{prof}] 第{epoch + 1}轮"
                        print(f"{label} …", flush=True)
                        sig = inspect.signature(run_task)
                        extra: dict[str, str] = {}
                        has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                        if 'tool_loading' in sig.parameters or has_varkw:
                            extra['tool_loading'] = mode
                        if 'harness_profile' in sig.parameters or has_varkw:
                            extra['harness_profile'] = prof
                        result = await run_task(task, provider, base=base / str(epoch) / mode / prof,
                                                timeout=timeout, **extra)
                        results.append(result)
                        print(f"{label} → {'PASS' if result.passed else 'FAIL'} "
                              f"in={result.input_tokens} out={result.output_tokens} "
                              f"tools={len(result.tool_calls)} {result.reason}", flush=True)
    return results


def main() -> int:
    # Windows redirected output can default to GBK, which cannot print all task notes.
    for output in (sys.stdout, sys.stderr):
        if hasattr(output, 'reconfigure'):
            output.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description="CodePulse Agent 合格评测")
    parser.add_argument("--model", help="provider 名字或模型名；默认取配置里的第一个")
    parser.add_argument("--only", help="只跑某些维度，逗号分隔：" + ",".join(DIMENSIONS))
    parser.add_argument("--task", help="只跑指定任务 id，逗号分隔")
    parser.add_argument("--repeat", type=int, default=1, help="每个任务重复几次（默认 1）")
    parser.add_argument("--timeout", type=float, default=600.0, help="单任务超时秒数")
    parser.add_argument("--json", help="把结果写到这个路径")
    parser.add_argument("--list", action="store_true", help="列出任务后退出")
    parser.add_argument("--min-rate", type=float, default=0.7, help="软维度通过率门槛")
    parser.add_argument('--tool-loading', choices=['full', 'adaptive', 'compare'], default='full',
                        help='完整工具、按需加载或配对对照；默认 full，不受环境开关影响')
    parser.add_argument('--harness-profile', choices=['slim', 'baseline', 'legacy', 'minimal', 'compare'], default='slim',
                        help='Harness 配置档位：slim（默认，与生产对齐）/ baseline / legacy / minimal，或 compare（baseline vs slim）')
    args = parser.parse_args()
    if args.tool_loading == 'compare' and args.harness_profile == 'compare':
        parser.error('--tool-loading compare 与 --harness-profile compare 不能同时启用')
    if args.repeat < 1 or args.timeout <= 0:
        parser.error('--repeat 须 ≥1，--timeout 须 >0')
    if not 0 <= args.min_rate <= 1:
        parser.error('--min-rate 须在 0 到 1 之间')

    if args.list:
        for task in TASKS:
            print(f"{task.dimension:<10} {task.id:<24} {task.notes}")
        return 0

    selected = TASKS
    if args.only:
        wanted = {item.strip() for item in args.only.split(",") if item.strip()}
        unknown = wanted - set(DIMENSIONS)
        if unknown:
            raise SystemExit(f"未知维度：{'、'.join(sorted(unknown))}")
        selected = [task for task in selected if task.dimension in wanted]
    if args.task:
        wanted_ids = {item.strip() for item in args.task.split(",") if item.strip()}
        if unknown_ids := wanted_ids - {task.id for task in TASKS}:
            parser.error('未知任务：' + '、'.join(sorted(unknown_ids)))
        selected = [task for task in selected if task.id in wanted_ids]
    if not selected:
        raise SystemExit("没有匹配的任务")

    provider, label = _pick_provider(args.model)
    print(f"被测模型：{label}    任务数：{len(selected)}    重复：{args.repeat}")
    started = time.monotonic()
    results = asyncio.run(_run_all(selected, provider, args.repeat, args.timeout,
                                   args.tool_loading, args.harness_profile))
    elapsed = round(time.monotonic() - started, 1)

    rules = {'min_rate': args.min_rate, 'repeat': args.repeat}
    if args.tool_loading == 'compare':
        report = compare(results, rules)
        for mode in ('full', 'adaptive'):
            print(f'\n  工具模式：{mode}')
            print(render([item for item in results if item.tool_loading == mode], report['strategies'][mode]))
        print(render_comparison(report))
    elif args.harness_profile == 'compare':
        report = compare(results, rules, group_by='harness_profile', modes=('baseline', 'slim'))
        for prof in ('baseline', 'slim'):
            print(f'\n  Harness 档位：{prof}')
            print(render([item for item in results if item.harness_profile == prof], report['strategies'][prof]))
        print(render_comparison(report))
    else:
        report = evaluate(results, rules)
        print(render(results, report))
    print(f"  耗时 {elapsed}s")

    if args.json:
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "model": label, "elapsed_s": elapsed, "tool_loading": args.tool_loading,
            "harness_profile": args.harness_profile, "report": report,
            "results": [
                {**asdict(item), 'final_text': item.final_text[:4000]}
                for item in results
            ],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  结果已写入 {path}")

    return 0 if report["verdict"] == "合格" else 1


if __name__ == "__main__":
    sys.exit(main())
