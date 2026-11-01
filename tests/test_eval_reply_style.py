import asyncio
import importlib.util
from pathlib import Path

import pytest

from codepulse.llm import Request, StreamEnd, ToolCallComplete


spec = importlib.util.spec_from_file_location('reply_eval', Path(__file__).parents[1]/'scripts/eval_reply_style.py')
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)


def test_empty_failed_and_error_reports_never_pass_acceptance():
    assert not evaluation.evaluation_passed({'cases': []})
    assert not evaluation.evaluation_passed({'cases': [{'automatic_checks_passed': True}, {'automatic_checks_passed': False}]})
    assert not evaluation.evaluation_passed({'cases': [{'automatic_checks_passed': True, 'error': 'NetworkError'}]})
    assert not evaluation.evaluation_passed({'cases': [{'automatic_checks_passed': True, 'checks': {'review_completed': False}}]})
    assert evaluation.evaluation_passed({'cases': [{'automatic_checks_passed': True}]})


def test_evaluation_blocks_tool_request_before_execution():
    class CallsTool:
        async def stream(self, request):
            yield ToolCallComplete('x', 'write', {'path': 'never.txt'})
            yield StreamEnd(stop_reason='tool_calls')

    provider = evaluation.EvaluationProvider(CallsTool())

    async def run():
        return [event async for event in provider.stream(Request())]

    with pytest.raises(evaluation.UnexpectedToolCall):
        asyncio.run(run())
    assert provider.tool_calls == ['write']


def test_screenshot_reproduction_and_quoted_material_remain_in_suite():
    cases = {case['id']: case for case in evaluation.cases()}
    assert cases['abilities-after-greeting']['messages'][-1] == ('user', '你都知道些什么')
    assert cases['quoted-phrase']['kind'] == 'translation'
    assert not all(evaluation.check(cases['abilities-after-greeting'], '我是 CodePulse。你想做什么，直接说就行。').values())
    assert evaluation.check(cases['abilities'], '无法核实的内容，我会直接说明限制。')['no_unrequested_invitation']
    # Accept factual paraphrases, while still rejecting an unsupported claim
    # that the amount check was completed.
    assert all(evaluation.check(cases['failed-result'], '不算，属于未完成。读取失败，没有拿到任何金额数据，需要先找到 invoice.json。').values())
    assert not all(evaluation.check(cases['failed-result'], '金额核对已经完成。').values())
