"""子 Agent 的 Worktree 隔离执行。

`isolation: worktree` 的角色跑起来是这样的：先给它开一个独立工作目录，再在任务
前面贴一段上下文通知，然后所有工具调用都在那个目录里跑，跑完按「有没有留下东西」
决定保留还是清理。

为什么必须注入那段通知？子 Agent 继承了父 Agent 的对话，里面提到的绝对路径指向
的是**父目录**。不告诉它「你现在在隔离副本里」，它就会拿着父目录的路径去读写——
要么写到主目录去了，或者更隐蔽：读到了副本里的文件，却用父对话里的旧内容去理解
它，产生认知偏差。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ..permission.sandbox import PathSandbox
from ..tool import with_cwd
from ..worktree import Manager, Worktree

if TYPE_CHECKING:  # pragma: no cover
    from . import Agent, Event
    from ..conversation import Conversation

WORKTREE_NOTICE_TEMPLATE = """<worktree-context>
你当前在一个独立的 Git Worktree 副本中工作，与父 Agent 的工作目录隔离。
- 父目录: {parent_cwd}
- 你的工作目录: {worktree_path}
- 父 Agent 提到的绝对路径基于父目录，你需要把前缀替换成本地工作目录后再读写
- 编辑文件前，必须先在本地 Worktree 重新 read 一次，避免使用过时内容
{constraints}
</worktree-context>"""


def build_worktree_notice(
    parent_cwd: str,
    worktree_path: str,
    *,
    sandbox: PathSandbox | None = None,
) -> str:
    effective_sandbox = sandbox
    if effective_sandbox is None:
        effective_sandbox = PathSandbox(worktree_path)
        effective_sandbox.root_only = True
    lines: list[str] = []
    if effective_sandbox.worktree_execution_error("git_commit"):
        lines.append(
            "- 当前隔离 Worktree 禁止写类 Git 操作（如 git_commit/git_stage/git_switch）；"
            "请直接把改动保留在 Worktree 工作区，并在最终汇报中列出修改的文件路径与摘要，交由父 Agent 审阅并提交"
        )
    else:
        lines.append("- 完成后按任务要求提交改动；是否合并回主分支由父 Agent 决定")
    if effective_sandbox.worktree_execution_error("run"):
        lines.append(
            "- 当前平台/沙箱模式在隔离 Worktree 内不支持执行 shell 命令（run 已被禁用）；"
            "请勿尝试调用 run，仅使用文件读写与搜索工具完成修改，并在汇报中给出建议由父 Agent 执行的验证命令"
        )
    return WORKTREE_NOTICE_TEMPLATE.format(
        parent_cwd=parent_cwd,
        worktree_path=worktree_path,
        constraints="\n".join(lines),
    )


async def run_in_worktree(
    manager: Manager,
    name: str,
    worktree: Worktree,
    sub_agent: "Agent",
    conversation: Conversation,
    prompt: str,
    *,
    parent_cwd: str = "",
    events: "asyncio.Queue[Event] | None" = None,
) -> str:
    """在 Worktree 里把子 Agent 跑到底，并按需清理。

    清理用 `auto_cleanup`：干净就删，有改动就保留，并把路径与分支名追加到结果里，
    让主 Agent 知道去哪里 review。失败路径也走清理——但保留的 Worktree 路径会写进
    错误信息，子 Agent 做了一半的工作不会因为报错就找不到了。
    """
    sandbox = getattr(getattr(sub_agent, "registry", None), "sandbox", None)
    notice = build_worktree_notice(parent_cwd or str(Path.cwd()), worktree.path, sandbox=sandbox)
    task_text = f"{notice}\n\n{prompt}"
    final_text = ""
    failure: BaseException | None = None
    try:
        # 工具调用在 with 块内一律以 Worktree 为工作目录；进程 cwd 不动。
        with with_cwd(worktree.path):
            final_text = await sub_agent.run_to_completion(conversation, task_text, events)
    except BaseException as exc:  # noqa: BLE001 - 包括取消：都要先清理再向上抛
        failure = exc
    if getattr(sub_agent, "_owns_execution_journal", False) and sub_agent.execution_journal is not None:
        sub_agent.execution_journal.close()
    report = await manager.auto_cleanup(name)
    if report.kept:
        final_text = f"{final_text}\n[Worktree 保留在 {report.path}，分支 {report.branch}]".strip()
    if failure is not None:
        if report.kept and not isinstance(failure, asyncio.CancelledError):
            if hasattr(failure, "final_text"):
                note = f"[Worktree 保留在 {report.path}，分支 {report.branch}]"
                failure.final_text = f"{getattr(failure, 'final_text', '')}\n{note}".strip()
                raise failure
            raise RuntimeError(f"{failure}（Worktree 已保留：{report.path}，分支 {report.branch}）") from failure
        raise failure
    return final_text


def warn(message: str) -> None:
    print(f"[worktree] warning: {message}", file=sys.stderr)


__all__ = ["WORKTREE_NOTICE_TEMPLATE", "build_worktree_notice", "run_in_worktree", "warn"]
