"""入口：加载配置 → 加载 Hook 与子 Agent 角色 → 启动 TUI。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__

if TYPE_CHECKING:
    from .worktree import Manager as WorktreeManager


def _load_worktrees(root: str) -> WorktreeManager | None:
    """Worktree 管理器；当前目录不是 git 仓库根目录时降级为「功能未启用」。

    降级而不是报错：CodePulse 在非 git 目录里也该能用，只是 `isolation: worktree`
    的角色会明确告诉调用方这项能力不可用。
    """
    from .worktree import Manager as WorktreeManager

    try:
        return WorktreeManager(root)
    except (ValueError, OSError) as exc:
        print(f"[codepulse] Worktree 功能未启用：{exc}", file=sys.stderr)
        return None


def _claim_client_scope(argv: list[str]) -> list[str]:
    """取出 `--client <scope>` 并设定作用域，返回剥掉该参数后的 argv。

    团队 pane 用 `python -m codepulse --teammate ...` 起子进程，那条路径不经过
    下面的终端默认值。桌面端派出的队员必须落在桌面作用域，否则它写下的会话会
    出现在终端的 `/resume` 里。命令行参数优先于环境变量（tmux 复用常驻 server，
    继承来的环境不一定是发起方的）。
    """
    from . import sessions as session_store

    rest: list[str] = []
    requested: str | None = None
    index = 0
    subcommands = {"run", "doctor", "automation", "desktop", "sessions"}
    while index < len(argv):
        item = argv[index]
        if item == "--" or item in subcommands:
            rest.extend(argv[index:])
            break
        if item == "--client":
            if index + 1 >= len(argv):
                raise SystemExit("--client 需要一个值：terminal 或 desktop")
            requested = argv[index + 1]
            index += 2
            continue
        if item.startswith("--client="):
            requested = item.split("=", 1)[1]
            index += 1
            continue
        rest.append(item)
        index += 1
    try:
        session_store.set_client(requested or session_store.CLIENT_TERMINAL)
    except ValueError as exc:
        raise SystemExit(f"--client {exc}") from exc
    return rest


def _usage() -> str:
    return (
        f"CodePulse v{__version__}\n"
        "用法：codepulse [--client terminal|desktop] [desktop | doctor | run ... | automation ... | sessions ... | --teammate ...]\n"
        "选项：\n"
        "  -h, --help      显示此帮助信息并退出\n"
        "  -V, --version   显示版本号并退出\n"
        "  --desktop       直接启动桌面端工作台（等价于子命令 desktop）\n"
        "  --client <域>   指定会话作用域（terminal / desktop）\n"
        "子命令：\n"
        "  desktop         启动 PySide6 桌面端工作台\n"
        "  doctor          运行环境、配置、日志与 MCP 自检（支持 --quick / --project）\n"
        "  run             非交互（headless）模式执行一次任务\n"
        "  sessions        预览归档或恢复终端历史会话\n"
        "  automation      后台定时任务与浏览器自动化服务"
    )


def _run_doctor_cli(argv: list[str]) -> int:
    import argparse
    import asyncio
    from .doctor import run_doctor_check

    parser = argparse.ArgumentParser(prog="codepulse doctor", description="运行环境、配置、日志与 MCP 自检")
    parser.add_argument("--project", "--cwd", dest="project", default=".", help="项目工作目录（默认当前目录）")
    parser.add_argument("--quick", action="store_true", help="仅检查本地环境与配置，不探测 MCP 服务")
    args = parser.parse_args(argv)
    report, _summary = asyncio.run(run_doctor_check(args.project, probe_mcp=not args.quick))
    print(report)
    return 0


def _launch_desktop(argv: list[str]) -> int:
    import importlib

    if argv:
        raise SystemExit(f"[codepulse] desktop 子命令不支持额外参数：{' '.join(argv)}")
    try:
        # 延迟动态加载桌面启动入口，维持非桌面层对 PySide6/desktop 包的解耦边界。
        desktop_launch = importlib.import_module("codepulse.desktop.shell.desktop_launch")
    except ImportError as exc:
        if exc.name and exc.name.partition(".")[0] in {"PySide6", "shiboken6"}:
            print("[codepulse] 缺少桌面依赖。请在源码目录运行 uv sync --locked，"
                  "或使用 pip install \"codepulse[desktop]\" 安装桌面端。", file=sys.stderr)
            return 1
        print(f"[codepulse] 无法启动桌面端（缺少 GUI 依赖或桌面模块）：{exc}", file=sys.stderr)
        return 1
    desktop_launch.main()
    return 0


def _maintain_sessions(argv: list[str]) -> int:
    import argparse

    from . import sessions

    parser = argparse.ArgumentParser(prog="codepulse sessions", description="本项目的终端会话维护")
    actions = parser.add_subparsers(dest="action", required=True)
    archive = actions.add_parser("archive", help="预览过期会话，指定 --apply 才移动")
    archive.add_argument("--days", type=int, required=True)
    archive.add_argument("--apply", action="store_true")
    restore = actions.add_parser("restore", help="按 ID 恢复已归档会话")
    restore.add_argument("session_id")
    args = parser.parse_args(argv)
    if sessions.current_client() != sessions.CLIENT_TERMINAL:
        parser.error("此命令只适用于终端会话")
    if args.action == "restore":
        if not sessions.restore_expired_session(Path.cwd(), args.session_id):
            print("无法恢复，请核对 ID、同名会话和目录权限。", file=sys.stderr)
            return 1
        print("已恢复", args.session_id)
        return 0
    if args.days <= 0:
        parser.error("--days 必须为正整数")
    ids = sessions.clean_expired_sessions(Path.cwd(), max_age_days=args.days, preview=not args.apply)
    print("已归档" if args.apply else "预览，未移动", len(ids), "个会话")
    for session_id in ids:
        print(session_id)
    return 0


def main() -> None:
    # 会话存储按客户端分域：终端与桌面端各自独立的记录。必须在读任何会话路径之前
    # 定下来（TUI 构造 `SessionController` 时就会用到，teammate 进程也会写会话）。
    argv = _claim_client_scope(sys.argv[1:])
    if argv and argv[0] in ("desktop", "--desktop"):
        from . import sessions as session_store
        session_store.set_client(session_store.CLIENT_DESKTOP)
        raise SystemExit(_launch_desktop(argv[1:]))
    if argv and argv[0] == 'sessions':
        raise SystemExit(_maintain_sessions(argv[1:]))
    if argv and argv[0] == "doctor":
        raise SystemExit(_run_doctor_cli(argv[1:]))
    if argv and argv[0] == 'automation':
        from .automation.__main__ import main as automation_main
        automation_main(argv[1:])
        return
    if argv and argv[0] == 'run':
        from .headless import main as headless_main
        raise SystemExit(headless_main(argv[1:]))
    if "--teammate" in argv:
        from .team.member_cli import main as member_main
        member_main(argv)
        return
    if any(arg in ("-h", "--help") for arg in argv):
        print(_usage())
        return
    if any(arg in ("-V", "--version") for arg in argv):
        print(f"codepulse {__version__}")
        return
    if argv:
        print(f"[codepulse v{__version__}] 不支持的参数：{' '.join(argv)}\n{_usage()}", file=sys.stderr)
        sys.exit(2)
    from . import userdirs
    from .runtime_logging import configure_app_logging

    configure_app_logging("tui.log", userdirs.path("logs"), handler_tag="_codepulse_tui_log")
    # 后台子进程的落盘记录也要在 TUI 入口对账：只在桌面端对账的话，"只用终端"
    # 的用户一旦崩溃，孤儿要等到下次开桌面端才有人清。预算压到 1.5s——启动快
    # 比清干净更重要，没处理完的记录会留到下次。
    try:
        from .background_registry import reconcile

        reconcile(budget=1.5)
    except Exception:  # noqa: BLE001 - 对账不能成为启动的新故障点
        pass
    from .config import ConfigError, load_effective, load_mcp_servers
    from .hook import load_with_pending as load_hooks_with_pending, warn_pending as warn_pending_hooks
    from .subagent import load_catalog
    from .task import Manager as TaskManager
    from .team import TeamManager
    from .tool import new_default_registry
    from .tui.app import CodePulseApp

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
    # 项目级 shell / http / prompt / subagent hooks 需要用户确认才激活（hook/trust.py）：
    # 待确认规则传给界面，由 /hooks allow 提供确认入口。
    hook_engine, pending_hook_rules = load_hooks_with_pending(root)
    warn_pending_hooks(pending_hook_rules)
    CodePulseApp(
        cfg.providers,
        registry=new_default_registry(root),
        mcp_servers=load_mcp_servers(root),
        hook_engine=hook_engine,
        pending_hook_rules=pending_hook_rules,
        # 角色目录与后台任务管理器由界面持有：Agent 工具与 4 个任务工具在
        # CodePulseApp 构造时注册，parent 回调因此能读到当时的主 Agent 基础设施。
        subagent_catalog=load_catalog(root),
        task_mgr=TaskManager(storage_dir=Path(root) / '.codepulse' / 'tasks' / 'terminal'),
        subagent_background=cfg.effective_enable_subagent_background(),
        worktree_mgr=_load_worktrees(root),
        team_mgr=TeamManager(root),
        coordinator_mode=cfg.coordinator_mode,
    ).run()


if __name__ == "__main__":
    main()
