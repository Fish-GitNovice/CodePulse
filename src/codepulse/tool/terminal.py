"""Execute and photograph an owned Windows console, never an arbitrary desktop."""
from __future__ import annotations

import json
import os
from typing import Any

from .base import BaseTool, Result, schema
from .ctx import cwd_from_ctx
from ..process_guard import check_process_command, ProcessProtectionError
from ..permission.blacklist import dangerous_command_reason
from ..secret_guard import redact_with_notice


def validate_terminal(args: dict[str, Any]) -> None:
    if set(args) - {'command', 'path', 'shell', 'timeout'}:
        raise ValueError('未知终端截图参数')
    for key in ('command', 'path'):
        if not isinstance(args.get(key), str) or not args[key].strip() or '\0' in args[key]:
            raise ValueError(f'{key} 必须为非空字符串且不包含空字符')
    if not args['path'].lower().endswith('.png'):
        raise ValueError('终端截图 path 必须使用 .png 后缀')
    if args.get('shell', 'cmd') not in {'cmd', 'powershell', 'pwsh'}:
        raise ValueError('终端截图 shell 必须为 cmd、powershell 或 pwsh')
    seconds = args.get('timeout', 120)
    if type(seconds) is not int or not 1 <= seconds <= 1800:
        raise ValueError('timeout 必须为 1–1800 的整数秒数')


class TerminalScreenshot(BaseTool):
    name = 'terminal_screenshot'
    requires_permission = True
    timeout = 1845
    description = (
        '在 Windows 独立可见终端中执行一次命令，并保存该窗口的真实 PNG 截图。'
        '用户要求终端运行截图、命令执行画面时优先使用此工具，不自行编写找窗口脚本。'
        'command 直接填写原始命令，无需嵌套 cmd /k 或启动窗口；默认 cmd，可选 powershell、pwsh。'
        '相对路径与命令均基于当前工作目录，截图限项目或受信任目录，已有文件不会覆盖。'
        '仅执行无需交互且会结束的命令，不用于服务器、watch、登录或交互程序。'
        '返回真实 stdout、stderr、退出码和截图路径；超时会终止本工具的进程树。'
        '截图成功不等于命令成功，失败后先核对输出与副作用，不要直接重跑；长输出只截当前窗口可见部分。'
        '截图后使用 read_image 查看实际画面；不支持任意已有窗口或整个桌面截图。'
    )
    parameters = schema(['command', 'path'], command='实际执行的完整命令', path='PNG 截图保存路径',
                        shell='命令解释器，默认 cmd')
    parameters['properties']['shell']['enum'] = ['cmd', 'powershell', 'pwsh']
    parameters['properties']['timeout'] = {
        'type': 'integer', 'minimum': 1, 'maximum': 1800,
        'description': '命令时间预算，整数秒，默认 120',
    }

    async def _execute(self, args: dict[str, Any]) -> Result:
        validate_terminal(args)
        from ..runtime_context import current_caller

        caller = current_caller()
        if caller is not None:
            agent = caller[0]
            run_allowed = getattr(agent, '_run_capability_allowed', None)
            if callable(run_allowed) and not run_allowed():
                return Result(
                    '当前环境已禁用或限制命令执行（run），terminal_screenshot 同步禁用，不得作为命令旁路使用。',
                    True,
                    'tool_filtered',
                )
        target = self.path(args['path'])
        if target.exists():
            return Result('截图目标已存在，请选择新的 PNG 路径；命令尚未执行。', True, 'file_exists')
        if os.name != 'nt':
            return Result('终端窗口截图目前仅支持 Windows；命令尚未执行。', True, 'unsupported_platform')
        try:
            check_process_command(args['command'])
        except ProcessProtectionError as exc:
            return Result(str(exc), True, 'process_protected')
        reason = dangerous_command_reason(args['command'])
        if reason:
            return Result(reason, True, 'dangerous_command')
        from ..terminal_capture import capture_terminal
        payload = await capture_terminal(args, cwd_from_ctx() or str(self.cwd), target)
        for key in ('stdout', 'stderr'):
            if isinstance(payload.get(key), str):
                payload[key] = redact_with_notice(payload[key])
        code = payload.pop('code', 'ok')
        return Result(json.dumps(payload, ensure_ascii=False), code != 'ok', code)
