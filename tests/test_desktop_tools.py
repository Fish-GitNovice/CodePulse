"""内置工具名单的唯一来源（P2-16）。

以前 `desktop.py` / `desktop/shell/desktop_panels.py` / `desktop/chat/desktop_chat.py` 各维护一份名单，
加一个工具要改三处。tkinter 层删除后剩两个消费方，这里锁住"同源"这件事本身。
"""

import json

import pytest

from codepulse.desktop import desktop_tools


@pytest.mark.parametrize(('output', 'expected'), [
    ('', ''),
    ('\n 页面加载失败：连接被拒绝\n额外诊断信息', '页面加载失败：连接被拒绝'),
    ('[hook <dispatch>] AttributeError: broken', '运行前检查未通过，本次工具未执行。'),
    ('Traceback (most recent call last):\nAttributeError: broken', '工具执行时发生内部错误，本次操作未完成。'),
    (json.dumps({'exit_code': 128, 'stderr': 'fatal: not a git repository\nhelp text'}), ''),
    (json.dumps({'exit_code': 1, 'stdout': 'partial output', 'stderr': ''}), ''),
    (json.dumps({'exit_code': -1, 'timed_out': True, 'timeout_seconds': 5, 'stdout': 'partial output'}),
     '命令执行超时（5 秒）'),
    (json.dumps({'timed_out': True}), '命令执行超时'),
    (json.dumps({'error': {'message': '网页无法打开'}}), '网页无法打开'),
    (json.dumps({'content': '   ', 'detail': '缺少必填参数'}), '缺少必填参数'),
    (json.dumps({'is_error': True, 'code': 'automation_error', 'content': '只接受 HTTP/HTTPS 网址'}),
     '只接受 HTTP/HTTPS 网址'),
    (json.dumps({'is_error': True, 'content': json.dumps({'exit_code': 2, 'stderr': 'invalid argument'})}),
     ''),
    (json.dumps({'is_error': True, 'content': '[hook] invalid'}), '运行前检查未通过，本次工具未执行。'),
    (json.dumps({'stderr': 'connection refused'}) + '\n[truncated]', 'connection refused'),
    ('[]', ''),
    ('null', ''),
    ('{"status":"error"}', ''),
    ('  原因   有多余空格  ', '原因 有多余空格'),
    ('长' * 1000, '长' * 60 + '…'),
])
def test_failure_reason_extracts_a_short_cause_without_raw_payloads(output, expected):
    assert desktop_tools.failure_reason(output) == expected


def test_tool_title_adds_reason_only_to_failed_operations():
    assert desktop_tools.tool_activity_title('browser', 'failed', '连接被拒绝') == '执行失败 · 控制浏览器 · 连接被拒绝'
    assert desktop_tools.tool_activity_title('run', 'failed') == '执行失败 · 运行'
    for state in ('requested', 'start', 'waiting', 'end', 'stopped'):
        assert desktop_tools.tool_activity_title('run', state, '旧错误') == desktop_tools.tool_activity_title('run', state)


def test_builtin_tools_match_the_tool_registry():
    """名单必须和工具层真正注册的内置工具一致（含核心精简配置与权限集合）。"""
    from codepulse.agent import META_TOOL_NAMES, types as agent_types
    from codepulse.permission import engine as perm_engine
    from codepulse.tool import new_default_registry
    from codepulse.toolnames import (
        AUTOMATION_TOOLS,
        BUILTIN_TOOL_NAMES,
        COMMAND_TOOLS,
        FILE_TOOLS,
        NETWORK_TOOLS,
        SKILL_TOOLS,
    )

    assert agent_types.META_TOOL_NAMES is META_TOOL_NAMES
    assert perm_engine.AUTOMATION_TOOLS is AUTOMATION_TOOLS
    assert perm_engine.FILE_TOOLS is FILE_TOOLS
    assert perm_engine.COMMAND_TOOLS is COMMAND_TOOLS
    assert perm_engine.NETWORK_TOOLS is NETWORK_TOOLS
    assert perm_engine.SKILL_TOOLS is SKILL_TOOLS

    registry = new_default_registry(".")
    for name in desktop_tools.BUILTIN_TOOLS:
        assert registry.get(name) is not None, name
    assert set(registry.names()) <= BUILTIN_TOOL_NAMES
    assert set(desktop_tools.BUILTIN_TOOLS) <= BUILTIN_TOOL_NAMES
    assert "open_preview" in BUILTIN_TOOL_NAMES

    # 非默认配置（仅保留核心工具）下按 BUILTIN_TOOLS 启停不应抛 KeyError。
    core_only = new_default_registry(".", include_vertical_tools=False)
    for name in desktop_tools.BUILTIN_TOOLS:
        if core_only.has_registered(name):
            core_only.disable(name)
            core_only.enable(name)


def test_builtin_labels_follow_the_naming_policy():
    """所有内置/元工具都显示中文，不漏掉技能与协作工具。"""
    from codepulse.toolnames import BUILTIN_TOOL_NAMES
    for name in BUILTIN_TOOL_NAMES:
        label, kind = desktop_tools.tool_display(name)
        assert label and kind, name
        assert label != name and any('\u4e00' <= c <= '\u9fff' for c in label), name
        assert desktop_tools.tool_activity_title(name, 'end') == '已' + label


def test_unknown_tools_fall_back_cleanly():
    assert desktop_tools.tool_display("mcp__weather__forecast") == (
        "weather/forecast", desktop_tools.UNKNOWN_TOOL,
    )
    assert desktop_tools.tool_display("mcp__notion__API-post-search") == (
        "notion/post-search", desktop_tools.UNKNOWN_TOOL,
    )
    assert desktop_tools.tool_display("mcp__tavily__tavily_search") == (
        "tavily/search", desktop_tools.UNKNOWN_TOOL,
    )
    assert desktop_tools.tool_label("nope") == "nope"


def test_every_ui_module_shares_one_source():
    """界面各层都从 desktop_tools 取名单，不再各留一份副本。"""
    from codepulse.desktop.chat import desktop_chat
    from codepulse.desktop.shell import desktop_loop
    from codepulse.desktop.shell import desktop_panels

    assert desktop_loop.BUILTIN_TOOLS is desktop_tools.BUILTIN_TOOLS
    assert desktop_panels.BUILTIN_TOOLS is desktop_tools.BUILTIN_TOOLS
    assert desktop_panels.tool_label is desktop_tools.tool_label
    assert desktop_chat.tool_display is desktop_tools.tool_display


def test_every_tool_category_has_a_registered_functional_icon():
    from codepulse.desktop.workspace.desktop_workspace import ICONS
    from codepulse.toolnames import LEGACY_TOOL_NAMES

    for name in desktop_tools.TOOL_VOCABULARY:
        symbol = desktop_tools.tool_icon(name)
        assert symbol in ICONS, name
        assert symbol != 'tool_plugin', name
    for legacy, current in LEGACY_TOOL_NAMES.items():
        assert desktop_tools.tool_icon(legacy) == desktop_tools.tool_icon(current)
    assert desktop_tools.tool_icon('browser') == 'browser'
    assert desktop_tools.tool_icon('browser_snapshot') == 'browser'
    assert desktop_tools.tool_icon('generate_video') == 'tool_video'
    assert desktop_tools.tool_icon('schedule') == 'clock'
    assert desktop_tools.tool_icon('mcp__unknown__action') == 'tool_plugin'


def test_tool_row_summary_prefers_run_description_and_cleans_inline_scripts():
    summary, hover = desktop_tools.tool_row_summary(
        'run',
        {'command': 'curl -s https://unpkg.com/three', 'description': '验证 Three.js 资源可达性'},
    )
    assert summary == '验证 Three.js 资源可达性'
    assert hover == '$ curl -s https://unpkg.com/three'

    py_cmd = 'python -c "from pathlib import Path; t=Path(\'index.html\').read_text(encoding=\'utf-8\'); print(len(t))"'
    py_summary, py_hover = desktop_tools.tool_row_summary('run', {'command': py_cmd})
    assert py_summary == '检查 index.html · python'
    assert py_hover.startswith('$ python -c')

    node_cmd = 'node -e "const fs=require(\'fs\'); const s=fs.readFileSync(\'three_test.js\',\'utf8\'); console.log(s.length)"'
    node_summary, _ = desktop_tools.tool_row_summary('run', {'command': node_cmd})
    assert node_summary == '检查 three_test.js · node'

    curl_cmd = 'curl -s -o three_test.js -w "%{http_code}" --max-time 25 https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.min.js'
    curl_summary, _ = desktop_tools.tool_row_summary('run', {'command': curl_cmd})
    assert curl_summary == '下载 three_test.js · cdn.jsdelivr.net'

    search_summary, search_hover = desktop_tools.tool_row_summary(
        'search',
        {'path': r'C:\Users\admin\Desktop\CodePulse\src\codepulse\ui_test.py', 'pattern': 'three'},
    )
    assert search_summary == 'three · codepulse/ui_test.py'
    assert search_hover == r'C:\Users\admin\Desktop\CodePulse\src\codepulse\ui_test.py'


def test_failure_reason_cleans_schema_validation_noise():
    raw = '参数 <arguments> 不符合工具 schema (additionalProperties) : Additional properties are not allowed'
    assert desktop_tools.failure_reason(raw) == '参数格式有误'
    missing = '参数 <arguments> 不符合工具 schema: \'path\' is a required property'
    assert desktop_tools.failure_reason(missing) == '缺少必填参数'
