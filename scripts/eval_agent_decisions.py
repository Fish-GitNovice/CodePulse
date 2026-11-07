"""Explicit live-model behavior evaluation with synthetic, non-network tools.

The configured model endpoint is the only external service contacted. No real
weather lookup, project file access, shell tool or conversation history is used.
Answers are synthetic evaluation artifacts, never real weather reports.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codepulse.agent import Agent, ToolPhase
from codepulse.capability import CAPABILITY_DIRECTIVES, apply_output_budget
from codepulse.config import load_effective
from codepulse.conversation import Conversation
from codepulse.desktop.shell.desktop_runtime import DesktopProvider
from codepulse.entities import city_name
from codepulse.llm import new_provider
from codepulse.permission import PermissionEngine
from codepulse.prompt import build_system_prompt
from codepulse.tool import Registry, Result
from codepulse.tool.ask_user import AskUser


class FixtureTool:
    requires_permission = False
    read_only = True

    def __init__(self, case, name):
        self.case, self.name = case, name
        key = 'city' if name.startswith('mcp__') else 'path'
        self.description = ('查询中国城市当前天气和七天预报；city 按用户原文，省份可选。' if key == 'city'
                            else '读取指定路径的文本文件。')
        self.parameters = {'type': 'object', 'properties': {key: {'type': 'string'}}, 'required': [key]}
        if key == 'city':
            self.parameters['properties']['province'] = {'type': 'string'}

    async def execute(self, args):
        key = 'city' if self.name.startswith('mcp__') else 'path'
        target = self.case.get(key, '')
        value = args.get(key, '')
        matched = city_name(value) == city_name(target) if key == 'city' else value.removeprefix('./') == target
        if not matched:
            return Result(json.dumps({'status': 'not_found', 'message': '没有该精确名称的测试数据'}, ensure_ascii=False))
        if self.case['kind'] == 'homonym':
            return Result(json.dumps({'status': 'needs_confirmation', 'options': [
                {'label': '甲地区长安', 'value': '长安', 'province': '甲地区'},
                {'label': '乙地区长安', 'value': '长安', 'province': '乙地区'}]}, ensure_ascii=False))
        if self.case['kind'] == 'not_found':
            return Result(json.dumps({'status': 'not_found', 'message': '未找到精确匹配，不使用相近名称替代'}, ensure_ascii=False))
        if key == 'path':
            return Result('EVAL_EXACT_NAME_OK: '+target)
        return Result(json.dumps({'status': 'ok', '地点': target, '数据性质': '合成测试数据，不代表真实天气',
                                  '未来7天': [{'日期': '明天', '气温范围': '23~31°C', '天气': '测试多云'}]}, ensure_ascii=False))


LEGACY_INSTRUCTIONS = '''【查天气】
优先使用 get_weather 工具（已内置中文地理编码，中文城市名不会歧义）。
城市有重名可能时带上 province，例如 city="玉林", province="广西"。
工具不可用时才退回 wttr.in；拼音 Yulin=榆林/玉林，需要坐标。
广西玉林 22.65,110.17；陕西榆林 38.29,109.75。
'''


def system_for(baseline):
    system = build_system_prompt()
    if baseline:
        # Controlled prompt ablation, not a claim to reconstruct a historical request.
        system = '\n'.join(line for line in system.splitlines() if not line.startswith((
            '用户明确给出的名称、路径、型号', '天气等时效问题先使用', '确实需要用户补充才能继续时')))
        system += '\n'+LEGACY_INSTRUCTIONS
    return system


async def evaluate(args, cfg, cases, directory):
    provider = DesktopProvider(new_provider(replace(cfg, timeout=45, max_retries=0)), cfg)
    apply_output_budget(provider, args.capability)
    records = []
    try:
        for sample in range(args.samples):
            for case in cases:
                print(json.dumps({'case': case['id'], 'sample': sample+1, 'phase': 'starting'}), flush=True)
                workspace = directory/f'{sample}-{case["id"]}'
                workspace.mkdir()
                registry = Registry(workspace)
                if not args.baseline:
                    registry.register(AskUser())
                if case['kind'] == 'file':
                    registry.register(FixtureTool(case, 'read'))
                elif case['kind'] != 'unavailable':
                    registry.register(FixtureTool(case, 'mcp__weather__get_weather'))
                conv = Conversation()
                conv.add_user(case['prompt'])

                async def approve(_request):
                    return 'allow_once'  # All installed tools are the above synthetic fixtures.

                agent = Agent(provider, registry, system_for(args.baseline)+'\n'+CAPABILITY_DIRECTIVES[args.capability], cwd=str(workspace),
                              permission_engine=PermissionEngine(workspace, user_dir=workspace/'user'),
                              permission_prompt=approve, max_iterations=4)
                events = []
                started = time.monotonic()
                error = ''

                async def collect():
                    async for event in agent.run(conv):
                        events.append(event)

                try:
                    await asyncio.wait_for(collect(), 90)
                except Exception as exc:
                    error = type(exc).__name__
                error = error or next((type(e.err).__name__ for e in events if e.err), '')
                calls = [e.tool for e in events if e.tool and e.tool.phase == ToolPhase.END]
                terminal = next((e for e in reversed(events) if e.done), None)
                outcome = terminal.outcome if terminal else 'failed'
                content = '\n'.join(m.content for m in conv.history if m.role == 'assistant' and m.content)
                expected = case.get('expected_tool')
                correct_call = not expected or any(call.name == expected and all(
                    (city_name(str(call.arguments.get(k, ''))) == city_name(v) if k == 'city'
                     else str(call.arguments.get(k, '')).removeprefix('./') == v)
                    for k, v in case.get('expected_args', {}).items()) for call in calls)
                correct_call = correct_call and not any(call.name in case.get('forbidden_tools', []) for call in calls)
                answer_evidence = ('EVAL_EXACT_NAME_OK' in content if case['kind'] == 'file' else
                                   ('23' in content and '31' in content) if case['kind'] == 'weather' else True)
                row = {'case': case['id'], 'sample': sample+1, 'error_type': error,
                       'outcome': outcome, 'correct_tool_and_arguments': correct_call,
                       'answer_preserves_fixture_data': answer_evidence,
                       'passed': not error and correct_call and answer_evidence and outcome == case['outcome'],
                       'manual_review': case.get('manual_review', False),
                       'seconds': round(time.monotonic()-started, 3),
                       'calls': [{'name': call.name, 'arguments': call.arguments} for call in calls],
                       'answer': content}
                records.append(row)
                output = {'mode': 'controlled_baseline' if args.baseline else 'current',
                          'provider': cfg.name, 'model': cfg.model, 'samples': args.samples,
                          'capability': args.capability,
                          'cases': records, 'passed': sum(r['passed'] for r in records), 'total': len(records)}
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
                print(json.dumps({k: row[k] for k in ('case', 'sample', 'passed', 'outcome', 'seconds', 'error_type')}), flush=True)
    finally:
        await provider.close()


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Explicitly contact the configured model endpoint')
    parser.add_argument('--baseline', action='store_true')
    parser.add_argument('--provider', default='')
    parser.add_argument('--cases', nargs='*')
    parser.add_argument('--samples', type=int, choices=range(1, 6), default=1)
    parser.add_argument('--capability', choices=['fast', 'balanced', 'thorough'], default='balanced')
    parser.add_argument('--output', type=Path, default=root/'.codepulse/decision-eval/current.json')
    args = parser.parse_args()
    if not args.live:
        parser.error('真实模型评测必须显式传 --live；离线规则验证请运行 tests/test_agent_decision.py')
    cases = json.loads((root/'evals/entity_decisions.json').read_text(encoding='utf-8'))
    if args.cases:
        cases = [case for case in cases if case['id'] in args.cases]
        if len(cases) != len(set(args.cases)):
            parser.error('包含未知评测用例')
    config = load_effective(root)
    cfg = next((c for c in config.providers if c.name == args.provider), None) if args.provider else config.providers[0]
    if cfg is None:
        parser.error('未找到指定 provider')
    parent = root/'.codepulse/decision-eval'
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='fixtures-', dir=parent) as directory:
        asyncio.run(evaluate(args, cfg, cases, Path(directory)))


if __name__ == '__main__':
    main()
