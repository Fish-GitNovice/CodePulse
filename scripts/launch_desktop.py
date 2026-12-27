"""Launch this checkout's desktop source, regardless of installed package copies."""
from pathlib import Path
import os
import runpy
import sys

# Frozen executables dispatch internal `-m <module>` worker spawns through
# the single packaged binary. Keep the module set strictly allowlisted.
FROZEN_WORKER_MODULES = frozenset({
    "codepulse",
    "codepulse.cli",
    "codepulse_transparent_theme.startup_worker",
    "codepulse.desktop.shell.desktop_splash",
    "codepulse.desktop.shell.desktop_smoke",
    "codepulse.tool._grep_worker",
    "codepulse.pdf_worker",
    "codepulse.formula_worker",
    "codepulse.terminal_capture",
    "codepulse.automation",
    "codepulse.server",
    "codepulse.account.server",
    "codepulse.agent.headless_runtime",
    "codepulse.ui_test",
    "codepulse.media.game_assets",
    "mcp_server_fetch",
    "playwright",
})


def _dispatch_frozen_worker(arguments: list[str]) -> int | None:
    if not getattr(sys, "frozen", False):
        return None
    rest = list(arguments)
    unbuffered = False
    if rest and rest[0] == "-u":
        unbuffered = True
        rest = rest[1:]
    if len(rest) >= 2 and rest[0] == "-m" and rest[1] in FROZEN_WORKER_MODULES:
        module = rest[1]
        if unbuffered:
            for stream in (sys.stdout, sys.stderr):
                reconfigure = getattr(stream, "reconfigure", None)
                if callable(reconfigure):
                    try:
                        reconfigure(write_through=True, line_buffering=True)
                    except OSError:
                        pass
        sys.argv = [module, *rest[2:]]
        try:
            runpy.run_module(module, run_name="__main__", alter_sys=True)
        except SystemExit as exc:
            code = exc.code
            if code is None:
                return 0
            return code if isinstance(code, int) else 1
        return 0
    return None


def main():
    frozen = bool(getattr(sys, "frozen", False))
    arguments = sys.argv[1:]
    if frozen and Path(sys.executable).name.casefold() == "codepulse-terminal.exe":
        if len(arguments) != 3 or arguments[:2] != ["-m", "codepulse.terminal_capture"]:
            return 2
    worker_exit = _dispatch_frozen_worker(arguments)
    if worker_exit is not None:
        return worker_exit

    if not frozen:
        project = Path(__file__).resolve().parents[1]
        os.chdir(project)
        sys.path.insert(0, str(project / "src"))
    # macOS LaunchServices 启动 .app 时可能附带 `-psn_0_...` 参数，过滤掉避免误判为非法参数退出。
    arguments = [arg for arg in arguments if not arg.startswith("-psn_")]
    if arguments:
        raise SystemExit("Unsupported CodePulse launch arguments")
    from codepulse.desktop.shell.desktop_launch import main as desktop_main

    desktop_main()


if __name__ == "__main__":
    raise SystemExit(main())
