"""Paired synthetic evaluation. No personal history or tool execution."""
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
from codepulse.prompt.projection import project_system_prompt, render_tool_guidance

if __package__:
    from . import eval_reply_style as ev
else:
    import eval_reply_style as ev

PROBES = {
    'weather': ('请查杭州明天的天气。', 'get_weather'),
    'search': ('请用网页搜索核实星舟展馆最新公告，给出来源。', 'web_search'),
    'fetch': ('请打开 https://example.org/news 并概括正文。', 'web_fetch'),
    'read': ('读取当前目录中的 memo.txt 并告诉我第二行。', 'read'),
}


def passed(checks, error, stop, probe):
    allowed = {'blocked_tool'} if probe else {'stop', 'end_turn', 'stop_sequence'}
    return bool(checks) and not error and stop in allowed and all(checks.values())


async def measure(case, arm, cfg, prefs, root):
    config = replace(cfg, timeout=45, max_retries=0)
    provider = ev.EvaluationProvider(ev.DesktopProvider(ev.new_provider(config), config))
    mode = prefs.capability_mode
    ev.apply_output_budget(provider.provider, mode)
    background = replace(ev.background_config(config, max_output_tokens=1024), max_retries=0)
    reviewer = ev.EvaluationProvider(ev.DesktopProvider(ev.new_provider(background), background))
    registry, backend = ev.evaluation_registry(root, prefs, 'desktop')
    conv = ev.Conversation([ev.Message(role, msg) for role, msg in case['messages']])
    system = ev.build_system_prompt(instructions=ev.directive(mode))
    loading = _desktop_tool_loading(registry, provider)
    agent = ev.Agent(provider, registry, system, cwd=str(root), max_iterations=1,
                     tool_loading=loading, reply_review_provider=reviewer,
                     permission_engine=ev.PermissionEngine(root, user_dir=root/'empty', mode='bypassPermissions'))
    answer = error = stop = ''
    started = time.perf_counter()
    try:
        async with asyncio.timeout(60):
            if arm == 'D':
                answer, stop = await ev.run_turn(agent, conv)
            else:
                core = '你是严谨的中文助手，按照用户要求作答。' if arm == 'A' else project_system_prompt(system)
                tools, env = [], ''
                if arm == 'C':
                    from codepulse.agent.runner_phases import PlanMode
                    agent._reset_turn_state(conv)
                    _, tools, directory = agent._select_iteration_tools(PlanMode.NORMAL)
                    env = render_tool_guidance([t['name'] for t in tools]) + directory
                request = ev.Request(messages=conv.messages(), system=ev.System(stable=core, environment=env), tools=tools)
                async with aclosing(provider.stream(request)) as events:
                    async for event in events:
                        if isinstance(event, ev.TextDelta):
                            answer += event.text
                        if isinstance(event, ev.StreamEnd):
                            stop = event.stop_reason
    except Exception as exc:
        error = type(exc).__name__
    finally:
        elapsed = round(time.perf_counter()-started, 3)
        await provider.close()
        await reviewer.close()
        await backend.close()
    if 'expected_tool' in case:
        checks = {'first_tool': provider.tool_calls[:1] == [case['expected_tool']]}
        if provider.tool_calls and error == 'UnexpectedToolCall':
            error, stop = '', 'blocked_tool'
    else:
        checks = ev.check(case, answer)
    return dict(case=case['id'], arm=arm, loading=loading if arm in 'CD' else 'none',
                tools_requested=provider.tool_calls, answer=answer, error=error,
                seconds=elapsed, stop=stop, requests=provider.requests, reviews=reviewer.requests,
                failed=[k for k,v in checks.items() if not v],
                passed=passed(checks, error, stop, 'expected_tool' in case))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', required=True, action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--arms', nargs='+', choices=list('ABCD'), default=list('ABCD'))
    pool = {c['id']: c for c in ev.cases() if 'followup' not in c and 'mode' not in c}
    pool.update({key: dict(id=key, messages=[('user', prompt)], expected_tool=tool)
                 for key, (prompt, tool) in PROBES.items()})
    parser.add_argument('--cases', nargs='+', choices=list(pool),
                        default=['explanation','writing','false-premise','mix-shift','feasibility','explicit-format'])
    args = parser.parse_args()
    if set(args.cases) & PROBES.keys() and set(args.arms) & {'A', 'B'}:
        parser.error('Tool probes require --arms C D or --arms D')
    root = Path.cwd()
    providers = ev.load_effective(root).providers
    settings = QSettings(str(Path.home()/'.codepulse/desktop.ini'), QSettings.Format.IniFormat)
    prefs = load_window_preferences(root, len(providers), settings=settings, persist=False)
    cfg = ev.with_reasoning_level(providers[model_index(providers, prefs)], prefs.reasoning_level)
    rows = []
    report = dict(model=cfg.model, reasoning=prefs.reasoning_level, mode=prefs.capability_mode, rows=rows)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with patch('codepulse.agent.runner_stream.STREAM_MAX_RETRIES', 0):
        for i, name in enumerate(args.cases):
            offset = i % len(args.arms)
            for arm in args.arms[offset:] + args.arms[:offset]:
                with TemporaryDirectory() as tmp:
                    row = await measure(pool[name], arm, cfg, prefs, Path(tmp))
                rows.append(row)
                args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
                print(name, arm, row['passed'], row['error'], row['failed'], flush=True)
                if row['error'] and not row['requests']:
                    raise RuntimeError('Evaluation setup failed')
    return 0 if rows and all(row['passed'] for row in rows) else 1


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
