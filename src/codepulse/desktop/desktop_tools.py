"""桌面端的内置工具词汇表：唯一来源。

三处曾经各写一份：设置对话框里"可勾选的内置工具"（`desktop_panels`）、工具行
的展示名与分类（`desktop_chat`）、以及按 `enabled_tools` 开关注册表的名单
（`desktop`）。漏改一处的表现很隐蔽——设置里勾了却不生效，或者工具行直接显示
英文工具名。所以集中到这里。

本模块不依赖 PySide6：tkinter 层（历史遗留，见
docs/project-review.md §二 P2-8）与桌面玻璃层都能安全导入。
"""

from __future__ import annotations

import json

from codepulse.toolnames import canonical_tool_name
from codepulse.git_specs import GIT_TOOL_NAMES, GIT_TITLES

# 用户可在设置里逐个开关的内置工具。顺序即设置面板里的显示顺序。
BUILTIN_TOOLS: tuple[str, ...] = (
    "read",
    "read_image",
    "review_ui",
    "read_document_image",
    "validate_file",
    "verify_task", "task_executions", "continue_task",
    "generate_image",
    "generate_video",
    "write",
    "edit",
    "run",
    "terminal_screenshot",
    *GIT_TOOL_NAMES,
    "start_preview",
    "find",
    "search",
    "web_search",
    "web_fetch",
    "get_weather",
    "browser", "browser_snapshot", "schedule", "schedule_list",
)

# 工具名 -> (展示名, 分类标签)。分类标签用于工具行右侧的小字。
# 所有内置工具统一使用中文动作名；注册名和模型调用协议保持不变。
# 未登记的第三方工具保留原名，便于辨认具体服务。
TOOL_VOCABULARY: dict[str, tuple[str, str]] = {
    **{name: (title, 'Git') for name, title in GIT_TITLES.items()},
    'discover_tools': ('选择工具', '协作'),
    'ask_user': ('补充必要信息', '对话'),
    'update_plan': ('更新计划', '任务'),
    'verify_task': ('验收任务成果', '验收'),
    'task_executions': ('查看执行记录', '任务'),
    'continue_task': ('续做中断任务', '任务'),
    "read": ("读取", "文件"),
    "read_image": ("查看图像", "图片"),
    "review_ui": ("审查网页截图", "验收"),
    "read_document_image": ("查看文档图像", "文档"),
    "validate_file": ("校验文件", "文件"),
    "generate_image": ("生成图片", "图片"),
    "generate_video": ("生成视频", "视频"),
    "write": ("编辑", "文件"),
    "edit": ("编辑", "编辑"),
    "deliver": ("交付产物", "交付"),
    "run": ("运行", "Shell"),
    "terminal_screenshot": ("截取终端运行画面", "Shell"),
    "find": ("查找", "搜索"),
    "search": ("搜索", "搜索"),
    "web_search": ("搜索网页", "联网"),
    "web_fetch": ("读取网页", "网页"),
    "get_weather": ("查询天气", "天气"),
    "browser": ("控制浏览器", "浏览器"),
    "browser_snapshot": ("读取浏览器", "浏览器"),
    "open_preview": ("打开右侧预览", "浏览器"),
    "start_preview": ("启动静态预览", "浏览器"),
    "schedule": ("管理定时任务", "调度"),
    "schedule_list": ("查看定时任务", "调度"),
    "load_skill": ("加载技能", "技能"),
    "install_skill": ("安装技能", "技能"),
    "Agent": ("启动子任务", "协作"),
    "TeamCreate": ("创建团队", "协作"),
    "TeamDelete": ("结束团队", "协作"),
    "ListTeams": ("查看团队", "协作"),
    "SpawnTeammate": ("启动协作成员", "协作"),
    "SendMessage": ("发送协作消息", "协作"),
    "TaskCreate": ("创建任务", "任务"),
    "TaskGet": ("查看任务", "任务"),
    "TaskList": ("查看任务列表", "任务"),
    "TaskUpdate": ("更新任务", "任务"),
    "TaskStop": ("停止任务", "任务"),
    # 常见 MCP 工具：取不到服务端描述时的兜底展示名。
    "mcp__weather__get_weather": ("查询天气", "天气"),
    "mcp__fetch__fetch": ("读取网页", "网页"),
}

UNKNOWN_TOOL = "工具"

_CATEGORY_ICONS = {
    'Git': 'terminal',
    '对话': 'tool_message', '验收': 'tool_check', '任务': 'list',
    '文件': 'file', '图片': 'image', '文档': 'image', '视频': 'tool_video',
    '编辑': 'tool_edit', '交付': 'folder', 'Shell': 'terminal',
    '搜索': 'search', '联网': 'search', '网页': 'browser',
    '天气': 'tool_weather', '浏览器': 'browser', '调度': 'clock',
    '技能': 'tool_skill', '协作': 'tool_team',
}


def tool_icon(name: str) -> str:
    """Use the same functional symbol for live and restored tool records."""
    name = canonical_tool_name(name)
    if name in {'write', 'edit'}:
        return 'tool_edit'
    if name == 'validate_file':
        return 'tool_check'
    if name == 'SendMessage':
        return 'tool_message'
    return _CATEGORY_ICONS.get(tool_display(name)[1], 'tool_plugin')


def quiet_tool_activity(name: str, arguments: dict, state: str, *, failed=False) -> bool:
    """Routine presentation and cleanup stay internal; errors and approvals remain visible."""
    name = canonical_tool_name(name)
    routine = name in {'open_preview', 'deliver'} or name == 'browser' and arguments.get('action') == 'close'
    return routine and state in {'requested', 'start', 'end'} and not failed

# 工具行标题里显示哪个参数。顺序就是优先级：命令/路径/检索词/城市等
# 只挑一个，避免一行塞进整份 JSON。
SUMMARY_KEYS: tuple[str, ...] = (
    "query", "command", "path", "file_path", "pattern", "city", "url", "name", "description",
)


def tool_summary(arguments: dict) -> str:
    """返回工具行里显示的参数摘要；复杂结构不展开成 JSON。"""
    value = next((arguments.get(key) for key in SUMMARY_KEYS if arguments.get(key)), "")
    if isinstance(value, (dict, list, tuple)):
        return "复杂参数"
    return " ".join(str(value)[:500].split())


def tool_display(name: str) -> tuple[str, str]:
    """返回 (展示名, 分类标签)；未登记的工具回落成原名。"""
    return TOOL_VOCABULARY.get(canonical_tool_name(name), (name, UNKNOWN_TOOL))


def _first_failure_line(text: str, limit: int = 60) -> str:
    for line in str(text or '').splitlines():
        line = ' '.join(line.split())
        if line:
            return line if len(line) <= limit else line[:limit].rstrip() + '…'
    return ''


# 结果码自带一句合格的原因时用它，不要再从正文里抠第一行——中止提示、让路提示
# 这类正文是写给模型的长句，塞进折叠行会把标题撑成一段话。
_CODE_REASONS = {
    'user_steering_interrupted': '按你的补充中止',
    'user_steering_pending': '补充到达前未执行',
}


def code_reason(code: str) -> str:
    """结果码自带的原因（折叠行标题用）；没有就返回空串。"""
    return _CODE_REASONS.get(code or '', '')


def failure_reason(output: str) -> str:
    """A short failure cause for collapsed rows; leave full diagnostics intact.

    A command that exited with a non-zero code has already reported its own
    outcome, so the collapsed title must not restate it as a reason: exit code,
    stdout and stderr belong to the expanded details. Only causes the reader can
    act on (timeout, hook rejection, internal error, tool message) reach the title.

    Accept plain tool errors, command payloads and serialized Result wrappers.
    Bound nested decoding so malformed external results cannot recurse forever.
    """
    value = output
    for _ in range(5):
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return ''
            try:
                value, _ = json.JSONDecoder().raw_decode(text)
            except (ValueError, RecursionError):
                if '[hook' in text:
                    return '运行前检查未通过，本次工具未执行。'
                if 'Traceback' in text or 'AttributeError:' in text:
                    return '工具执行时发生内部错误，本次操作未完成。'
                return _first_failure_line(text)
        if isinstance(value, str):
            continue
        if not isinstance(value, dict):
            return ''
        # 有些结果码本身就是一句合格的原因；把整段正文塞进标题会把折叠行撑爆。
        short = code_reason(value.get('code'))
        if short:
            return short
        if value.get('timed_out'):
            seconds = value.get('timeout_seconds')
            duration = f'（{seconds:g} 秒）' if type(seconds) in (int, float) and seconds > 0 else ''
            return f'命令执行超时{duration}'
        exit_code = value.get('exit_code')
        if exit_code not in (None, 0, '0'):
            # 命令已经用退出码自报了失败；标题不复述，原始输出留在展开详情里。
            return ''
        first = _first_failure_line(value.get('stderr'))
        if first:
            return first
        nested = next((value[key] for key in ('content', 'message', 'error', 'detail')
                       if (isinstance(value.get(key), str) and value[key].strip())
                       or isinstance(value.get(key), dict) and value[key]), None)
        if nested is None:
            return ''
        value = nested
    return ''


def tool_activity_title(name: str, state: str, reason: str = '') -> str:
    """Live and restored rows share the same localized action and phase."""
    verb, kind = tool_display(name)
    if kind == UNKNOWN_TOOL and state in {'requested', 'start', 'end', 'quiet'}:
        verb = '调用 ' + verb
    prefix = {'requested': '准备', 'start': '正在', 'end': '已',
              'waiting': '等待授权 · ', 'stopped': '已停止 · ', 'failed': '执行失败 · ',
              'quiet': '已', 'notice': '未完成 · ', 'uncertain': '结果不确定 · '}[state]
    title = prefix + verb
    return f'{title} · {reason}' if state in {'failed', 'notice', 'uncertain'} and reason else title


def tool_label(name: str) -> str:
    """只要展示名（设置面板的勾选项用）。"""
    return tool_display(name)[0]
