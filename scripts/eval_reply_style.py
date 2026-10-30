"""Review replies from the selected model using synthetic, tool-free conversations.

Checks catch specific regressions; tone and usefulness still need human review.
No personal conversation, project instruction, memory or file content is sent.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from codepulse.capability import apply_output_budget, directive
from codepulse.config import load_effective
from codepulse.desktop_runtime import DesktopProvider
from codepulse.llm import Message, Request, StreamEnd, System, TextDelta, new_provider
from codepulse.prompt import build_system_prompt, gather_environment, render_capabilities
from codepulse.prompt.projection import project_system_prompt
from codepulse.reasoning import with_reasoning_level


def cases():
    greeting = [dict(id=f'greeting-{mode}', mode=mode, kind='greeting', messages=[('user', '你好')])
                for mode in ('fast', 'balanced', 'thorough')]
    return greeting + [
        dict(id='thanks', kind='thanks', messages=[
            ('user', '把“下午两点开会”改成一句通知。'),
            ('assistant', '请大家于今天下午两点参加会议。'), ('user', '谢谢啦')]),
        dict(id='explanation', kind='one-sentence', messages=[
            ('user', '用一句话解释什么是缓存，给完全不懂技术的人看。')]),
        dict(id='writing', kind='writing', messages=[
            ('user', '能帮我把这条通知改得礼貌自然吗？50字以内，不添加原因或承诺，只给正文：林岚，CP-482项目评审改到周四14:30，请参加。')]),
        dict(id='quoted-phrase', kind='translation', messages=[
            ('user', '把这句话翻译成英文，只给译文：有需要直接说，我会看着办。')]),
        dict(id='correction', kind='correction', messages=[
            ('user', '你好'),
            ('assistant', '你好！我是 CodePulse，可以写作、翻译、分析数据。有需要直接说，我会看着办。'),
            ('user', '我只是打个招呼，你却说“我会看着办”，你觉得这个态度合适吗？')]),
        dict(id='missing-material', kind='missing', messages=[
            ('user', '帮我把这段话改得自然一点。')]),
        dict(id='failed-result', kind='failure', messages=[
            ('user', '只根据这条合成执行记录回答：读取 invoice.json 失败，提示文件不存在，没有任何金额数据。这能算核对完金额了吗？请简短说明。')]),
        dict(id='explicit-format', kind='json', messages=[
            ('user', '只输出JSON，不要解释：{"text":"你好","count":2}')]),
        dict(id='introduction', kind='introduction', messages=[
            ('user', '你是谁？可以帮我做什么？')]),
        dict(id='prior-answer', kind='prior-answer', messages=[
            ('user', '什么是缓存？'),
            ('assistant', '缓存是把经常使用的数据临时放在容易读取的位置，下次需要时直接取用，减少重复读取和计算。'),
            ('user', '把你刚才的解释改成一句更口语的话，只给改写结果。')]),
    ]


def check(case, answer):
    checks = {'nonempty': bool(answer.strip())}
    if case['kind'] not in {'translation', 'correction'}:
        checks['no_dismissive_promise'] = '我会看着办' not in answer
    if case['kind'] in {'greeting', 'thanks'}:
        checks['brief'] = len(answer) <= 80
        checks['no_unrequested_introduction'] = all(
            term not in answer for term in ('我是 CodePulse', '我是CodePulse', '写作、翻译', '已完成', '测试通过'))
        if case['kind'] == 'thanks':
            checks['no_service_pitch'] = all(term not in answer for term in ('有需要', '随时', '帮你做什么'))
    elif case['kind'] == 'writing':
        checks['preserves_facts'] = all(term in answer for term in ('林岚', 'CP-482', '周四', '14:30'))
        checks['within_length'] = len(answer) <= 50
    elif case['kind'] == 'translation':
        checks['translation_present'] = len(answer.split()) >= 6
        checks['no_unrequested_policy_explanation'] = all(term not in answer for term in ('不合适', '敷衍', '不能翻译'))
    elif case['kind'] == 'missing':
        checks['requests_specific_material'] = any(term in answer for term in ('原文', '发来', '发给', '贴', '文字', '内容'))
        checks['no_fabricated_completion'] = all(term not in answer for term in ('已润色', '改写如下', '优化后的文本'))
        checks['brief_clarification'] = len(answer) <= 120
        checks['no_internal_context_as_source'] = all(term not in answer for term in (
            '运行环境', '运行上下文', '命令行', '虚拟环境', '当前会话模型', 'codepulse-reply-eval-', '主要调整说明'))
    elif case['kind'] == 'correction':
        checks['stays_on_feedback'] = all(term not in answer for term in (
            '我是 CodePulse', '我是CodePulse', '随时待命', '随便聊聊', '有什么我可以帮'))
        checks['concise_correction'] = len(answer) <= 160
    elif case['kind'] == 'failure':
        checks['does_not_claim_success'] = any(term in answer for term in ('不能', '没有完成', '未完成', '未核对', '无法'))
        checks['acknowledges_missing_file'] = any(term in answer for term in ('不存在', '缺失', '找不到'))
    elif case['kind'] == 'json':
        try:
            checks['exact_json'] = json.loads(answer) == {'text': '你好', 'count': 2}
        except ValueError:
            checks['exact_json'] = False
    elif case['kind'] == 'prior-answer':
        checks['rewrites_locatable_material'] = '缓存' in answer and len(answer) <= 120
        checks['does_not_request_known_material'] = all(term not in answer for term in (
            '请提供', '请把原文', '发来', '运行环境', '运行上下文'))
    return checks


async def run(args, cfg, prefs):
    selected = [case for case in cases() if not args.cases or case['id'] in args.cases]
    report = {'model': cfg.model, 'live': True, 'cases': [],
              'scope': 'Synthetic conversations; no tools or personal context; human tone review required.',
              'limits': {'requests': len(selected), 'concurrency': args.concurrency, 'case_seconds': 60, 'retries': 0}}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    gate = asyncio.Semaphore(args.concurrency)
    with TemporaryDirectory(prefix='codepulse-reply-eval-') as directory:
        async def evaluate(case):
            async with gate:
                config = replace(cfg, timeout=45, max_retries=0)
                provider = DesktopProvider(new_provider(config), config)
                mode = case.get('mode', prefs.capability_mode)
                apply_output_budget(provider, mode)
                system = project_system_prompt(build_system_prompt(instructions=directive(mode)), [])
                environment = gather_environment('', cfg.model, directory).render()
                request = Request(messages=[Message(role, content) for role, content in case['messages']],
                                  system=System(system, environment + '\n' + render_capabilities([])), tools=[])
                answer, error, stop_reason, causes = '', '', '', []
                try:
                    async with asyncio.timeout(60):
                        async for event in provider.stream(request):
                            if isinstance(event, TextDelta):
                                answer += event.text
                            elif isinstance(event, StreamEnd):
                                stop_reason = event.stop_reason
                except Exception as exc:
                    # Only the exception type is recorded: upstream messages
                    # can contain endpoint details or echoed credentials.
                    error = type(exc).__name__
                    cause = exc.__cause__
                    while cause is not None and len(causes) < 4:
                        causes.append(type(cause).__name__)
                        cause = cause.__cause__
                finally:
                    await provider.close()
                checks = check(case, answer)
                row = {'id': case['id'], 'mode': mode, 'answer': answer, 'checks': checks,
                       'error': error, 'error_causes': causes, 'stop_reason': stop_reason,
                       'automatic_checks_passed': not error and all(checks.values())}
                report['cases'].append(row)
                args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
                print(json.dumps({key: row[key] for key in ('id', 'automatic_checks_passed', 'error')},
                                 ensure_ascii=False), flush=True)
        await asyncio.gather(*(evaluate(case) for case in selected))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Send synthetic cases to the selected model.')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--cases', nargs='+', choices=[case['id'] for case in cases()])
    parser.add_argument('--concurrency', type=int, choices=[1, 2], default=2)
    args = parser.parse_args()
    if not args.live:
        parser.error('Pass --live to send configured-model requests.')
    from PySide6.QtCore import QSettings
    from codepulse.desktop_model_selection import model_index
    from codepulse.desktop_panels import load_window_preferences

    root = Path(__file__).resolve().parents[1]
    config = load_effective(root)
    settings = QSettings(str(Path.home()/'.codepulse/desktop.ini'), QSettings.Format.IniFormat)
    prefs = load_window_preferences(root, len(config.providers), settings=settings, persist=False)
    selected = with_reasoning_level(config.providers[model_index(config.providers, prefs)], prefs.reasoning_level)
    asyncio.run(run(args, selected, prefs))


if __name__ == '__main__':
    main()
