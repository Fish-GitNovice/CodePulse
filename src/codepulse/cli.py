"""入口：加载配置 → 加载 Hook 与子 Agent 角色 → 启动 TUI。"""

from __future__ import annotations

import sys

from . import __version__
from .config import ConfigError, load_effective, load_mcp_servers
from .hook import load as load_hooks
from .subagent import load_catalog
from .task import Manager as TaskManager
from .tui.app import CodePulseApp
from .tool import new_default_registry
from .team import TeamManager
from .worktree import Manager as WorktreeManager


def _load_worktrees(root: str) -> WorktreeManager | None:
    """Worktree 管理器；当前目录不是 git 仓库根目录时降级为「功能未启用」。

    降级而不是报错：CodePulse 在非 git 目录里也该能用，只是 `isolation: worktree`
    的角色会明确告诉调用方这项能力不可用。
    """
    try:
        return WorktreeManager(root)
    except (ValueError, OSError) as exc:
        print(f"[codepulse] Worktree 功能未启用：{exc}", file=sys.stderr)
        return None


def main() -> None:
    if "--teammate" in sys.argv[1:]:
        from .team.member_cli import main as member_main
        member_main(sys.argv[1:])
        return
    try:
        # 项目级 .codepulse/config.yaml → 用户级 ~/.codepulse/config.yaml 全局默认，
        # 与桌面端同一套解析口径。
        cfg = load_effective(".")
    except ConfigError as exc:
        print(f"[codepulse v{__version__}] 配置错误：{exc}", file=sys.stderr)
        sys.exit(1)

    root = "."
    # Hook 规则、子 Agent 角色、Worktree 管理器都在启动期一次性准备好：加载错误
    # 只打 stderr，不阻断启动。过期 Worktree 的清理由界面在挂载后异步跑一次。
    CodePulseApp(
        cfg.providers,
        registry=new_default_registry(root),
        mcp_servers=load_mcp_servers(root),
        hook_engine=load_hooks(root),
        # 角色目录与后台任务管理器由界面持有：Agent 工具与 4 个任务工具在
        # CodePulseApp 构造时注册，parent 回调因此能读到当时的主 Agent 基础设施。
        subagent_catalog=load_catalog(root),
        task_mgr=TaskManager(),
        subagent_background=cfg.effective_enable_subagent_background(),
        worktree_mgr=_load_worktrees(root),
        team_mgr=TeamManager(root),
        coordinator_mode=cfg.coordinator_mode,
    ).run()


if __name__ == "__main__":
    main()
