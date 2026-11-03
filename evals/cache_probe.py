"""Probe a configured endpoint with an identical stable prefix; no config writes."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT))

from codepulse.config import load_effective  # noqa: E402
from codepulse.llm import Message, Request, System, new_provider  # noqa: E402
from codepulse.prompt import build_system_prompt  # noqa: E402
from evals.harness.runner import MeteredProvider  # noqa: E402
from evals.harness.spec import TaskResult  # noqa: E402


def summarize(receipts):
    measured = [r for r in receipts if r.get('usage_available') and r.get('cache_read_available')]
    hits = sum(r.get('cache_read', 0) for r in measured)
    return {'status': 'hit' if hits else 'measured_miss' if measured else 'not_reported',
            'requests': len(receipts), 'cache_measured_requests': len(measured),
            'cache_read': hits, 'cache_write': sum(r.get('cache_write', 0) for r in receipts),
            'usage_complete': all(r.get('usage_available') for r in receipts) and bool(receipts)}


async def probe(provider, repeat=3, timeout=60):
    result = TaskResult('cache-probe', 'context', False, '')
    metered = MeteredProvider(provider, result)
    # Identical requests isolate endpoint behavior from tool disclosure and history growth.
    stable = build_system_prompt() + '\n' + ('Cache probe static reference. ' * 800)
    error = ''
    for _ in range(repeat):
        request = Request(system=System(stable=stable), messages=[Message('user', '只回复 OK。')],
                          max_output_tokens=1024, routine_continuation=True)
        async def consume():
            async for _ in metered.stream(request):
                pass
        try:
            await asyncio.wait_for(consume(), timeout)
        except Exception as exc:
            error = type(exc).__name__  # Never persist credentials or raw transport errors.
            break
    return {**summarize(result.request_usage), 'error': error, 'receipts': result.request_usage,
            'input_tokens': result.input_tokens, 'output_tokens': result.output_tokens,
            'scope': '相同前缀探针，仅代表本端点本次观测；不代表业务任务的缓存命中率或费用。'}


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model')
    parser.add_argument('--mode', choices=['auto', 'ephemeral'], default='auto')
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument('--timeout', type=float, default=60)
    parser.add_argument('--json', type=Path)
    args = parser.parse_args()
    if args.repeat < 2 or args.timeout <= 0:
        parser.error('repeat must be >=2 and timeout >0')
    configs = load_effective(ROOT).providers
    selected = [c for c in configs if not args.model or args.model in {c.name, c.model}]
    if not selected:
        parser.error('没有匹配的已配置模型')
    cfg = selected[0]
    if args.mode == 'ephemeral' and cfg.protocol != 'openai-compat':
        parser.error('ephemeral probe requires openai-compat')
    report = asyncio.run(probe(new_provider(replace(cfg, prompt_cache=args.mode)), args.repeat, args.timeout))
    report.update(model=f'{cfg.name}/{cfg.model}', mode=args.mode)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report['error'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
