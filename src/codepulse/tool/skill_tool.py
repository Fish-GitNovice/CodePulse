"""tool.json 声明的专属工具：以 exec 脚本实现，stdin 收 JSON 参数。

不走 BaseTool 的字符串参数校验——专属工具的 input_schema 是任意
function calling schema，参数结构由 Skill 作者声明、由脚本自己解释。
脚本本身也有 30 秒超时，避免绕过 Registry 直接调用时卡死。
"""
from __future__ import annotations

import asyncio

import json
from pathlib import Path
from typing import Any

from ..skills.types import ToolSpec
from .base import Result
from .ctx import cwd_from_ctx
from ..child_env import filtered_environment
from ..process_runtime import run_process
from ..process_guard import ProcessProtectionError
from ..secret_guard import redact_with_notice
from ..shell_runtime import extension_argv

SKILL_TIMEOUT = 30.0


class SkillTool:
    timeout = SKILL_TIMEOUT + 5.0

    def __init__(self, spec: ToolSpec) -> None:
        self.spec = spec
        self.name = spec.name
        self.description = spec.description or spec.name
        self.parameters = spec.input_schema
        self.requires_permission = False
        # 脚本可能有任意副作用，按非只读处理：不参与只读并发批次。
        self.read_only = False

    def _argv(self) -> list[str]:
        return extension_argv(self.spec.command[0], self.spec.command[1:], base_dir=Path(self.spec.base_dir))

    async def execute(self, args: str | dict[str, Any]) -> Result:
        try:
            if isinstance(args, str):
                args = json.loads(args or "{}")
            if not isinstance(args, dict):
                raise ValueError("工具参数必须是 JSON 对象")
            payload = json.dumps(args, ensure_ascii=False).encode("utf-8")
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return Result(str(exc), True, "invalid_arguments")
        try:
            if self.spec.plugin_approval is not None and not await asyncio.to_thread(self.spec.plugin_approval.current):
                return Result("插件已停用或发生变化，已拒绝执行技能脚本", True, "plugin_untrusted")
            approval = self.spec.project_approval
            if approval is not None and not await asyncio.to_thread(approval.current, self.spec):
                return Result("项目技能授权已撤销或内容发生变化，已拒绝执行脚本", True, "skill_untrusted")
            # Match the base used for fingerprinting relative script arguments.
            cwd = self.spec.base_dir if approval or self.spec.plugin_approval else cwd_from_ctx() or self.spec.base_dir
            env = filtered_environment()
            if self.spec.plugin_approval:
                env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
            captured = await run_process(
                argv=self._argv(), stdin=payload, cwd=str(cwd),
                # Skill 是过了信任门的本机脚本（未确认的根本不会加载），所以按
                # "用户自己的代码"给全继承、只剔凭据。用白名单会静默砍掉脚本依赖
                # 的自定义变量（EDITOR / GIT_SSH_COMMAND / 自己的 *_CONFIG），
                # 表现为"脚本行为不对"而没有任何错误提示。
                timeout=SKILL_TIMEOUT, output_limit=8192, env=env,
            )
        except ProcessProtectionError as exc:
            return Result(str(exc), True, 'process_protected')
        except (OSError, ValueError) as exc:
            return Result(f"无法执行专属工具脚本：{exc}", True, "skill_tool_error")
        if captured.timed_out:
            return Result("专属工具执行超过 30 秒，进程清理" + ("已完成" if captured.cleanup_complete else "尚待核对"), True, "timeout")
        if not captured.output_complete:
            return Result('专属工具已退出，输出未完整关闭；请将后台任务输出重定向到日志后核对结果', True, 'skill_tool_error')
        stdout = captured.stdout.decode('utf-8', 'replace') + ('\n[truncated]' if captured.stdout_truncated else '')
        stderr = captured.stderr.decode('utf-8', 'replace') + ('\n[truncated]' if captured.stderr_truncated else '')
        # Skill 脚本同样可能 cat 凭据文件或打印敏感配置：与 bash / read / MCP
        # 同一脱敏口径（secret_guard 的登记值 + 形态规则），不能因为是"过了
        # 信任门的用户脚本"就豁免——脱敏挡的是工具结果落盘，不是脚本本身。
        stdout = redact_with_notice(stdout)
        stderr = redact_with_notice(stderr)
        # run_process 已按 output_limit 限住单条流大小；正文上限交给 BaseTool
        # 的 limit_result，超长时它会把全文归档并给出可读的预览信封。
        output = stdout.strip()
        if captured.exit_code != 0:
            err_text = stderr.strip()
            out_text = stdout.strip()
            if err_text and out_text:
                detail = f"stderr:\n{err_text}\n\nstdout:\n{out_text}"
            else:
                detail = err_text or out_text or '(无输出)'
            return Result(f"exit {captured.exit_code}: {detail}", True, "skill_tool_error")
        return Result(output or "(无输出)")
