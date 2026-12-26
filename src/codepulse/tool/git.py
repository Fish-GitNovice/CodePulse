"""Git is exposed as bounded argv tools, not shell fragments."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from ..git_specs import GIT_READ_TOOLS, GIT_SCHEMAS, GIT_TITLES, GIT_TOOL_NAMES
from ..secret_guard import redact_with_notice
from .base import BaseTool, Result, MAX_CONTENT, archive_redacted_text
from .ctx import cwd_from_ctx
from ..permission.sandbox import PathSandbox

_GIT_PREVIEW_HEAD = 4_000
_GIT_PREVIEW_TAIL = 2_000


def _bound_git_field(text: str) -> str:
    limit = _GIT_PREVIEW_HEAD + _GIT_PREVIEW_TAIL
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:_GIT_PREVIEW_HEAD]}\n...[omitted {omitted} chars; full output archived]...\n{text[-_GIT_PREVIEW_TAIL:]}"

_GUIDANCE = {
    'git_diff': 'staged=true 查看暂存区；默认查看未暂存差异；未跟踪文件先 read 查看。',
    'git_stage': '只暂存 paths 中明确指定的文件或目录；先核对 git_status 和 git_diff。',
    'git_unstage': '仅撤销暂存，保留工作文件，支持仓库首次提交前取消暂存。',
    'git_commit': '先检查 git_diff(staged=true)；只提交暂存区，不自动 add、不 amend、不修改用户身份。',
    'git_branch': 'create 创建分支不自动切换；delete 只删除已合并分支。',
    'git_switch': '切换已有分支；有已跟踪文件未提交修改时停止，保留用户修改。',
    'git_fetch': '获取已配置远端的更新；默认 origin，不改变工作文件。',
    'git_pull': '仅允许快进，禁止自动变基或暂存；有修改或分叉时返回实际失败。',
    'git_push': '只推送指定本地分支，默认当前分支；默认 origin，不强推、不删除远端分支。推送前核对 git_remotes 和用户授权。',
    'git_remote': '添加或移除具名远端配置；修改前核对目标；登录信息使用系统 Git 凭据管理器。',
    'git_clone': '克隆到项目内新目录；已有非空目录不覆盖；使用系统凭据，不在 url 中填写密码。',
}


class GitTool(BaseTool):
    # Covers repository checks + the bounded network operation + final status.
    timeout = 420

    def __init__(self, cwd: str | Path, sandbox: PathSandbox | None = None, *, name: str) -> None:
        super().__init__(cwd, sandbox)
        self.name = name
        self.read_only = name in GIT_READ_TOOLS
        self.requires_permission = not self.read_only
        self.timeout = 60 if self.read_only else 420
        self.parameters = GIT_SCHEMAS[name]
        self.description = (GIT_TITLES[name] + '。使用系统 Git，返回真实仓库状态与执行结果。'
                            + _GUIDANCE.get(name, '') + 'path 默认为当前工作目录；失败后先核对状态，不盲目重放操作。')

    async def _execute(self, args: dict[str, Any]) -> Result:
        from ..git_runtime import execute_git, GitError
        try:
            payload = await execute_git(self.name, args, cwd_from_ctx() or self.cwd, self.sandbox)
        except GitError as exc:
            return Result(redact_with_notice(str(exc)), True, exc.code)
        code = ('timeout' if payload.get('timed_out') else 'git_error'
                if 'exit_code' in payload and payload['exit_code'] != 0 else 'ok')
        # `git diff` / `git show` 直接把文件原文给模型，和 `read`、`run`、`search`
        # 是同一条出口。少了这一步，用 diff 看一眼明文配置就绕开了其他三条。
        for key in ('stdout', 'stderr', 'patch', 'remotes'):
            if isinstance(payload.get(key), str):
                payload[key] = redact_with_notice(payload[key])
        if isinstance(payload.get('remotes'), list):
            payload['remotes'] = [
                redact_with_notice(item) if isinstance(item, str) else item
                for item in payload['remotes']
            ]
        if isinstance(payload.get('commits'), list):
            payload['commits'] = [
                {
                    k: (redact_with_notice(v) if isinstance(v, str) else v)
                    for k, v in item.items()
                } if isinstance(item, dict) else (redact_with_notice(item) if isinstance(item, str) else item)
                for item in payload['commits']
            ]
        encoded = json.dumps(payload, ensure_ascii=False)
        raw_len = len(encoded)
        was_truncated = bool(payload.get('output_truncated'))
        archive = ""
        if raw_len > MAX_CONTENT:
            # Archive the complete redacted JSON payload to the active session before
            # bounding inline preview fields so no diff/log evidence is silently lost.
            archive = await asyncio.to_thread(archive_redacted_text, encoded)
            for key in ('stdout', 'stderr', 'patch'):
                if isinstance(payload.get(key), str):
                    payload[key] = _bound_git_field(payload[key])
            if isinstance(payload.get('commits'), list) and len(payload['commits']) > 50:
                payload['commits'] = payload['commits'][:50]
            payload['output_truncated'] = True
            payload['output_complete'] = False
            if archive:
                payload['archive_path'] = archive
                payload['how_to_read'] = (
                    '完整 Git 输出已归档；如需查看被省略部分，请用 read(path=archive_path, offset=..., limit=...) 分段读取。'
                )
            was_truncated = True
            encoded = json.dumps(payload, ensure_ascii=False)
            if len(encoded) > MAX_CONTENT:
                fallback: dict[str, Any] = {
                    'exit_code': payload.get('exit_code'),
                    'code': code,
                    'timed_out': bool(payload.get('timed_out')),
                    'output_truncated': True,
                    'output_complete': False,
                    'original_size': raw_len,
                    'hint': 'Git 输出超过限制，请缩小路径、commit 数量或历史范围。',
                }
                if archive:
                    fallback['archive_path'] = archive
                    fallback['how_to_read'] = (
                        '完整 Git 输出已归档；如需查看被省略部分，请用 read(path=archive_path, offset=..., limit=...) 分段读取。'
                    )
                encoded = json.dumps(fallback, ensure_ascii=False)
                return Result(
                    encoded,
                    code != 'ok',
                    'git_output_limit',
                    truncated=True,
                    raw_size=raw_len,
                    returned_size=len(encoded),
                    archive_path=archive,
                )
        return Result(
            encoded,
            code != 'ok',
            code,
            truncated=was_truncated,
            raw_size=raw_len,
            returned_size=len(encoded),
            archive_path=archive,
        )


def git_tools(cwd: str | Path, sandbox: PathSandbox | None = None) -> list[GitTool]:
    return [GitTool(cwd, sandbox, name=name) for name in GIT_TOOL_NAMES]
