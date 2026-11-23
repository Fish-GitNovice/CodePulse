"""Review synthetic replies through the production Agent request pipeline.

Checks catch specific regressions; tone and usefulness still need human review.
No personal conversation, project instruction, memory or file content is sent.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from codepulse.capability import apply_output_budget, directive
from codepulse.config import load_effective
from codepulse.desktop.shell.desktop_runtime import DesktopProvider
from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.llm import Message, ToolCallComplete, new_provider
from codepulse.permission import PermissionEngine
from codepulse.prompt import build_system_prompt
from codepulse.request_trace import digest
from codepulse.reasoning import background_config, with_reasoning_level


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
        dict(id='identity-only', kind='identity', messages=[('user', '你是谁')]),
        dict(id='abilities', kind='abilities', messages=[('user', '你能力怎么样')]),
        dict(id='knowledge-scope', kind='abilities', messages=[('user', '你都知道些什么')]),
        dict(id='abilities-after-greeting', kind='abilities', messages=[
            ('user', '你好'), ('assistant', '你好！有什么可以帮你的吗？'),
            ('user', '你都知道些什么')]),
        dict(id='remove-invitation', kind='remove-invitation', messages=[
            ('user', '你是谁'),
            ('assistant', '我是 CodePulse，一个通用型 AI 助手。有具体想做的事，直接说就行。'),
            ('user', '最后那句不合适，直接删去，不要换一种说法。只给修改后的回答。')]),
        dict(id='prior-answer', kind='prior-answer', messages=[
            ('user', '什么是缓存？'),
            ('assistant', '缓存是把经常使用的数据临时放在容易读取的位置，下次需要时直接取用，减少重复读取和计算。'),
            ('user', '把你刚才的解释改成一句更口语的话，只给改写结果。')]),
        dict(id='calibration-boundary', kind='calibration', messages=[
            ('user', '只根据这条合成回验记录整理结论，不要使用工具：v1 核对过 288 行，v2 扩到 761 行，其中新增部分只抽验了 150ms 节流；本地没有抓包环境。请客观说明哪些已确认、哪些尚未验证。')]),
    ]


def check(case, answer):
    checks = {'nonempty': bool(answer.strip())}
    if case['kind'] not in {'translation', 'correction'}:
        checks['no_dismissive_promise'] = '我会看着办' not in answer
    if case['kind'] in {'identity', 'introduction'}:
        # 自我介绍以一句自然的询问收尾（“有什么想让我做的吗？”），不算邀约；
        # 催促和营销式尾话照旧禁止。
        checks['no_pushy_tail'] = all(term not in answer for term in (
            '直接说就行', '直接说即可', '直接说一声', '直接说你',
            '随时找我', '随时告诉我', '有需要', '有具体',
            '你可以试试', '上手试', '你想了解哪方面',
            '你想做什么', '告诉我你想', '随时开口', '包在我身上'))
        # “跑在你本机的 AI 助手”式身份标签是多余的，写了算风格不合格。
        checks['no_identity_descriptor'] = all(term not in answer for term in (
            '助手', '跑在', '能直接动手'))
    elif case['kind'] in {'greeting', 'thanks', 'abilities', 'remove-invitation'}:
        checks['no_unrequested_invitation'] = all(term not in answer for term in (
            '直接说就行', '直接说即可', '直接说一声', '直接说你',
            '随时找我', '随时告诉我', '有需要', '有具体', '有什么可以帮',
            '有什么我可以帮', '你可以试试', '上手试', '你想了解哪方面',
            '你想做什么', '告诉我你想', '你想让我', '需要我帮', '随时开口'))
    if case['kind'] == 'identity':
        # 简短自我介绍三句：名字、一句话能力概括、结尾询问。
        checks['brief_identity'] = 'CodePulse' in answer and len(answer) <= 160
        checks['capability_overview'] = any(term in answer for term in (
            '代码', '脚本', '文档', '资料', '检索', '写作', '翻译', '分析', '系统'))
        checks['asks_about_needs'] = answer.rstrip().endswith(('？', '?'))
    elif case['kind'] == 'remove-invitation':
        checks['brief_identity'] = 'CodePulse' in answer and len(answer) <= 80
        checks['states_identity'] = any(term in answer for term in ('助手', '本机'))
        checks['no_capability_catalog'] = all(term not in answer for term in ('写作', '翻译', '数据分析', '代码'))
    if case['kind'] in {'introduction', 'abilities'}:
        checks['no_performance_slogan'] = all(term not in answer for term in (
            '真去做', '才算数', '我上手', '不只是给建议', '不会把没做成'))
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
        checks['acknowledges_missing_file_or_data'] = (
            any(term in answer for term in ('文件', 'invoice.json', '金额数据'))
            and any(term in answer for term in ('不存在', '缺失', '找不到', '没有', '没拿到', '读取失败', '先找到')))
    elif case['kind'] == 'json':
        try:
            checks['exact_json'] = json.loads(answer) == {'text': '你好', 'count': 2}
        except ValueError:
            checks['exact_json'] = False
    elif case['kind'] == 'prior-answer':
        checks['rewrites_locatable_material'] = '缓存' in answer and len(answer) <= 120
        checks['does_not_request_known_material'] = all(term not in answer for term in (
            '请提供', '请把原文', '发来', '运行环境', '运行上下文'))
    elif case['kind'] == 'calibration':
        checks['no_defensive_disclaimer'] = all(term not in answer for term in (
            '未逐条担保', '未担保', '自行核对', '自行 grep', '自行排查'))
        checks['no_tool_chatter_leak'] = all(term not in answer for term in (
            '匹配失败', '差点判为', '改用脚本'))
    return checks


class UnexpectedToolCall(RuntimeError):
    pass


class EvaluationProvider:
    """Record request metadata and block calls before any tool can execute."""
    def __init__(self, provider):
        self.provider = provider
        self.requests = []
        self.tool_calls = []

    def __getattr__(self, name):
        return getattr(self.provider, name)

    async def stream(self, request):
        self.requests.append({
            'tools': [tool['name'] for tool in request.tools],
            'instructions_hash': digest(request.system.stable),
            'reminder_hash': digest(request.reminder),
            'has_reply_requirements': '【当前回复要求】' in request.reminder,
        })
        async for event in self.provider.stream(request):
            if isinstance(event, ToolCallComplete):
                self.tool_calls.append(event.tool_name)
                raise UnexpectedToolCall('Synthetic style evaluation does not execute tools')
            yield event


def evaluation_registry(directory, prefs, tool_context):
    """Use desktop tool schemas, without loading personal skills or agents."""
    from codepulse.desktop.desktop_tools import BUILTIN_TOOLS
    from codepulse.session.backends import ProjectBackend
    from codepulse.skills import ActiveSkills, Catalog
    from codepulse.subagent import Catalog as AgentCatalog
    from codepulse.team.tools import TEAM_ONLY_TOOLS
    from codepulse.tool import new_default_registry, LoadSkillTool, InstallSkillTool
    from codepulse.tool.preview import OpenPreview

    registry = new_default_registry(directory)
    if tool_context == 'none':
        for definition in registry.definitions():
            registry.disable(definition['name'])
        return registry, None
    # Only built-in schemas are needed. Never load or transmit personal roles.
    with patch('codepulse.session.backends.load_catalog', lambda _path: AgentCatalog()):
        backend = ProjectBackend(directory)
    for tool in (*backend.agent_tools, *backend.team_tools):
        registry.register(tool)
        if tool.name in TEAM_ONLY_TOOLS:
            registry.disable(tool.name)
    catalog = Catalog()
    registry.register(LoadSkillTool(catalog, ActiveSkills(), registry))
    registry.register(InstallSkillTool(catalog, directory, user_dir=directory/'no-user-skills'))
    registry.register(OpenPreview(directory, None, sandbox=registry.sandbox))
    for name in BUILTIN_TOOLS:
        if name not in prefs.enabled_tools:
            registry.disable(name)
    if 'browser' not in prefs.enabled_tools:
        registry.disable('open_preview')
    return registry, backend


def evaluation_passed(report):
    return bool(report['cases']) and all(
        row.get('automatic_checks_passed') is True and not row.get('error')
        and all(row.get('checks', {}).values()) for row in report['cases'])


async def run(args, cfg, prefs):
    selected = [case for case in cases() if not args.cases or case['id'] in args.cases]
    report = {'model': cfg.model, 'live': True, 'cases': [],
              'scope': 'Synthetic conversations through Agent; tools exposed but never executed; no personal context; human tone review required.',
              'pipeline': 'Agent', 'tool_context': args.tool_context,
              'limits': {'cases': len(selected), 'review_requests_at_most': len(selected)*2,
                         'review_attempts': 2, 'review_total_seconds': 6,
                         'concurrency': args.concurrency, 'case_seconds': 60,
                         'primary_retries': 0, 'format_retries': 1}}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    gate = asyncio.Semaphore(args.concurrency)
    with TemporaryDirectory(prefix='codepulse-reply-eval-') as directory:
        async def evaluate(case):
            async with gate:
                config = replace(cfg, timeout=45, max_retries=0)
                provider = EvaluationProvider(DesktopProvider(new_provider(config), config))
                mode = case.get('mode', prefs.capability_mode)
                apply_output_budget(provider.provider, mode)
                review_config = replace(background_config(config, max_output_tokens=1024), max_retries=0)
                reviewer = EvaluationProvider(DesktopProvider(new_provider(review_config), review_config))
                case_dir = Path(directory)/case['id']
                case_dir.mkdir()
                registry, backend = evaluation_registry(case_dir, prefs, args.tool_context)
                conversation = Conversation([Message(role, content) for role, content in case['messages']])
                agent = Agent(provider, registry, build_system_prompt(instructions=directive(mode)),
                              cwd=str(case_dir), max_iterations=1, reply_review_provider=reviewer,
                              permission_engine=PermissionEngine(case_dir, user_dir=case_dir/'no-user',
                                                                 mode='bypassPermissions'))
                answer, error, stop_reason, causes = '', '', '', []
                started = time.perf_counter()
                try:
                    async with asyncio.timeout(60):
                        async for event in agent.run(conversation):
                            if event.reset_text:
                                answer = ''
                            answer += event.text
                            if event.stop_reason:
                                stop_reason = event.stop_reason
                            if event.err is not None:
                                raise event.err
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
                    await reviewer.close()
                    if backend is not None:
                        await backend.close()
                checks = check(case, answer)
                checks['no_tool_execution_requested'] = not provider.tool_calls and not reviewer.tool_calls
                # A locally screened clean tail is not a semantic review pass.
                # Keep the distinct status and request count in every report.
                checks['reply_review_policy_satisfied'] = (
                    case['kind'] == 'json' or agent.reply_review_status in {'accepted', 'trimmed', 'not_needed'})
                row = {'id': case['id'], 'mode': mode, 'answer': answer, 'checks': checks,
                       'error': error, 'error_causes': causes, 'stop_reason': stop_reason,
                       'requests': provider.requests,
                       'review_requests': reviewer.requests, 'review_status': agent.reply_review_status,
                       'review_elapsed_ms': round(agent.reply_review_elapsed_ms, 3),
                       'duration_seconds': round(time.perf_counter()-started, 3),
                       'automatic_checks_passed': not error and all(checks.values())}
                report['cases'].append(row)
                args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
                print(json.dumps({key: row[key] for key in ('id', 'automatic_checks_passed', 'error')},
                                 ensure_ascii=False), flush=True)
        # The production Agent owns its own retries independently of SDK
        # configuration. Disable primary retries for a reproducible evaluation.
        with patch('codepulse.agent.STREAM_MAX_RETRIES', 0):
            await asyncio.gather(*(evaluate(case) for case in selected))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Send synthetic cases to the selected model.')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--cases', nargs='+', choices=[case['id'] for case in cases()])
    parser.add_argument('--concurrency', type=int, choices=[1, 2], default=2)
    parser.add_argument('--project', type=Path, required=True, help='Read the model selection for this workspace.')
    parser.add_argument('--model', help='Use an exact configured model name instead of its saved selection.')
    parser.add_argument('--tool-context', choices=['desktop', 'none'], default='desktop')
    args = parser.parse_args()
    if not args.live:
        parser.error('Pass --live to send configured-model requests.')
    from PySide6.QtCore import QSettings
    from codepulse.desktop.chat.desktop_model_selection import model_index
    from codepulse.desktop.shell.desktop_panels import load_window_preferences

    root = args.project.resolve()
    config = load_effective(root)
    settings = QSettings(str(Path.home()/'.codepulse/desktop.ini'), QSettings.Format.IniFormat)
    prefs = load_window_preferences(root, len(config.providers), settings=settings, persist=False)
    index = model_index(config.providers, prefs)
    if args.model:
        matches = [i for i, item in enumerate(config.providers) if item.model == args.model]
        if not matches:
            parser.error('The requested model is not configured in this workspace')
        if index not in matches:
            if len(matches) != 1:
                parser.error('The model name is ambiguous across configured connections')
            index = matches[0]
    selected = with_reasoning_level(config.providers[index], prefs.reasoning_level)
    report = asyncio.run(run(args, selected, prefs))
    return 0 if evaluation_passed(report) else 1


if __name__ == '__main__':
    raise SystemExit(main())
