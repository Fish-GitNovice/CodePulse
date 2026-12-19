"""Tests for post-write syntax checks, rg search fast-path, and scenario skill auto-mounting."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import io
import json
import subprocess

from codepulse.agent import Agent
from codepulse.agent.runner_phases import _turn_document_skill_flags
from codepulse.agent.runner_tools import _syntax_check_note
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.skills import ActiveSkills, Catalog, SkillSource
from codepulse.skills.types import Skill, SkillMeta
from codepulse.tool import new_default_registry, search
from codepulse.tool.load_skill import LoadSkillTool


class _ScriptProvider:
    name = model = 'offline'
    context_window = 200_000

    def __init__(self, scripts):
        self.scripts = scripts
        self.requests = []

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        for event in self.scripts[index]:
            yield event


def test_syntax_check_note_flags_broken_formats_and_ignores_valid_or_bom(tmp_path):
    assert _syntax_check_note(tmp_path / 'ok.py', b'\xef\xbb\xbfdef f(x):\n    return x + 1\n') == ''
    assert _syntax_check_note(tmp_path / 'ok.json', b'{"a": [1, 2]}') == ''
    assert _syntax_check_note(tmp_path / 'ok.toml', b'key = "value"\n') == ''
    assert _syntax_check_note(tmp_path / 'ok.yaml', b'items:\n  - one\n') == ''
    assert _syntax_check_note(tmp_path / 'notes.md', b'{{{ not code') == ''

    py_note = _syntax_check_note(tmp_path / 'bad.py', b'def f(:\n    pass\n')
    assert '第 1 行' in py_note and '语法检查提示' in py_note

    json_note = _syntax_check_note(tmp_path / 'bad.json', b'{"a": 1,}')
    assert '第 1 行' in json_note and '语法检查提示' in json_note

    toml_note = _syntax_check_note(tmp_path / 'bad.toml', b'a = [1, 2')
    assert '语法检查提示' in toml_note

    yaml_note = _syntax_check_note(tmp_path / 'bad.yaml', b'a: [1, 2\n')
    assert '语法检查提示' in yaml_note


def test_agent_write_and_edit_append_nonblocking_syntax_warning(tmp_path):
    registry = new_default_registry(tmp_path)
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'no-user', mode='bypassPermissions')
    provider = _ScriptProvider([
        [ToolCallComplete('w1', 'write', {'path': 'broken.py', 'content': 'def broken(:\n    pass\n'}),
         StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('e1', 'edit', {
            'path': 'broken.py',
            'old_string': 'def broken(:\n    pass',
            'new_string': 'def broken():\n    pass',
        }), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('fixed'), StreamEnd()],
    ])
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine)
    conv = Conversation([Message('user', 'create broken.py and fix it')])

    async def collect():
        return [ev async for ev in agent.run(conv)]

    out = asyncio.run(collect())
    assert out[-1].done and not out[-1].err
    tool_results = [block for msg in conv.history for block in msg.tool_results]
    assert len(tool_results) == 2
    assert not tool_results[0].is_error
    assert '语法检查提示' in tool_results[0].content and '请顺手修复' in tool_results[0].content
    assert not tool_results[1].is_error
    assert '语法检查提示' not in tool_results[1].content


def test_grep_truncation_includes_directory_distribution_under_truncated_prefix(tmp_path):
    (tmp_path / 'alpha').mkdir()
    (tmp_path / 'beta').mkdir()
    for i in range(60):
        (tmp_path / 'alpha' / f'a{i:02d}.py').write_text('target_token\n', encoding='utf-8')
        (tmp_path / 'beta' / f'b{i:02d}.py').write_text('target_token\n', encoding='utf-8')
    res = asyncio.run(search.Grep(tmp_path).execute({'path': str(tmp_path), 'pattern': 'target_token'}))
    assert res.truncated and '分布提示：' in res.content
    assert 'alpha/' in res.content and 'beta/' in res.content
    non_truncated = [line for line in res.content.splitlines() if not line.startswith('[truncated')]
    assert len(non_truncated) == 100


def test_grep_rg_fast_path_filters_secrets_reports_distribution_and_falls_back(tmp_path, monkeypatch):
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'app.py').write_text('match_here = 1\n', encoding='utf-8')
    (tmp_path / 'src' / 'bad_enc.bin').write_bytes(b'\xff\xfe')
    (tmp_path / '.env').write_text('SECRET=match_here\n', encoding='utf-8')

    monkeypatch.setattr(search, '_RG_FILE_THRESHOLD', 1)
    monkeypatch.setattr(search, '_rg_executable', lambda: 'rg')

    rg_events = [
        json.dumps({'type': 'match', 'data': {
            'path': {'text': '.env'}, 'lines': {'text': 'SECRET=match_here\n'}, 'line_number': 1,
        }}),
        json.dumps({'type': 'match', 'data': {
            'path': {'text': './src/app.py'}, 'lines': {'text': 'match_here = 1\n'}, 'line_number': 1,
        }}),
        json.dumps({'type': 'match', 'data': {
            'path': {'text': 'src/bad_enc.bin'}, 'lines': {'bytes': 'Zm9v'}, 'line_number': 1,
        }}),
    ]

    orig_popen = subprocess.Popen
    rg_calls: list[list[str]] = []

    class FakeRgPopen:
        def __init__(self, payload: bytes, returncode: int) -> None:
            self.stdout = io.BytesIO(payload)
            self.returncode = returncode

        def poll(self) -> int:
            return self.returncode

        def terminate(self) -> None:
            pass

        def wait(self, timeout=None) -> int:
            return self.returncode

        def kill(self) -> None:
            pass

    def fake_popen(cmd, **kwargs):
        if cmd and cmd[0] == 'rg':
            rg_calls.append(list(cmd))
            return FakeRgPopen(('\n'.join(rg_events) + '\n').encode('utf-8'), 0)
        return orig_popen(cmd, **kwargs)

    monkeypatch.setattr(search.subprocess, 'Popen', fake_popen)
    res = asyncio.run(search.Grep(tmp_path).execute({'path': str(tmp_path), 'pattern': 'match_here'}))
    assert not res.is_error
    assert len(rg_calls) == 1
    assert 'src/app.py:1:match_here = 1' in res.content
    assert '.env' not in res.content
    assert 'decode_error' in res.content and 'src/bad_enc.bin' in res.content

    # Exit code 2 (e.g. lookaround unsupported by rg) must fall back transparently to Python worker.
    def fake_unsupported(cmd, **kwargs):
        if cmd and cmd[0] == 'rg':
            rg_calls.append(list(cmd))
            return FakeRgPopen(b'', 2)
        return orig_popen(cmd, **kwargs)

    monkeypatch.setattr(search.subprocess, 'Popen', fake_unsupported)
    fallback_res = asyncio.run(search.Grep(tmp_path).execute({'path': str(tmp_path), 'pattern': r'(?<=match_)here'}))
    assert not fallback_res.is_error
    assert len(rg_calls) == 2
    assert 'src/app.py:1:match_here = 1' in fallback_res.content


def test_turn_document_skill_flags_and_auto_attach(tmp_path):
    code_conv = Conversation([Message('user', '修复 src/app.py 的登录 bug')])
    assert _turn_document_skill_flags(code_conv) == (False, False)

    doc_conv = Conversation([Message('user', '校验 report.docx 并核对 slides.pptx')])
    assert _turn_document_skill_flags(doc_conv) == (True, False)

    sheet_conv = Conversation([Message('user', '统计 sales.csv 的汇总值')])
    assert _turn_document_skill_flags(sheet_conv) == (False, True)

    registry = new_default_registry(tmp_path)
    catalog = Catalog()
    catalog.register(Skill(SkillMeta('documents', 'docs'), 'DOC_SKILL_SENTINEL', str(tmp_path), SkillSource.BUILTIN))
    catalog.register(Skill(SkillMeta('spreadsheets', 'sheets'), 'SHEET_SKILL_SENTINEL', str(tmp_path), SkillSource.BUILTIN))
    active = ActiveSkills()
    registry.register(LoadSkillTool(catalog, active, registry))
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'no-user', mode='bypassPermissions')
    provider = _ScriptProvider([[TextDelta('ok'), StreamEnd()]])
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, active_skills=active)

    async def collect(conv):
        return [ev async for ev in agent.run(conv)]

    asyncio.run(collect(sheet_conv))
    env = provider.requests[0].system.environment
    assert 'SHEET_SKILL_SENTINEL' in env and 'DOC_SKILL_SENTINEL' not in env
