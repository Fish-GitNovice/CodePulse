"""Standalone automation service and maintenance CLI, without the chat UI."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys

from .client import AutomationUnavailable, ensure_service, request
from .paths import automation_home


def main(argv=None):
    parser = argparse.ArgumentParser(description='CodePulse 浏览器与持久化调度服务')
    parser.add_argument('command', choices=['start', 'serve', 'status', 'stop', 'list', 'execute', 'notify', 'install-browser', 'enable-startup', 'disable-startup'])
    parser.add_argument('--home', type=Path, default=automation_home())
    parser.add_argument('--project', type=Path, default=Path.cwd())
    parser.add_argument('--task-id')
    parser.add_argument('--run-id')
    parser.add_argument('--resume-from')
    args = parser.parse_args(argv)
    if args.command == 'serve':
        from .server import serve
        serve(args.home)
        return
    if args.command == 'execute':
        from .runner import execute_agent
        if not args.task_id or not args.run_id:
            parser.error('execute 需要 --task-id 和 --run-id')
        asyncio.run(execute_agent(args.home, args.task_id, args.run_id, resume_from=args.resume_from))
        return
    if args.command == 'notify':
        from .notifications import show_notification
        show_notification(args.home, args.run_id)
        return
    if args.command == 'install-browser':
        import importlib.util
        if importlib.util.find_spec('playwright') is None:
            parser.exit(1, '需要安装可选依赖 codepulse[browser]（pip install "codepulse[browser]"）后才能安装 Chromium\n')
        raise SystemExit(subprocess.call([sys.executable, '-m', 'playwright', 'install', 'chromium']))
    if args.command.endswith('startup'):
        from .startup import set_startup
        print(set_startup(args.command == 'enable-startup', args.home))
        return
    try:
        if args.command == 'start':
            result = ensure_service(home=args.home)
        else:
            method = {'status': 'health', 'stop': 'shutdown', 'list': 'schedule_list'}[args.command]
            result = request(method, args.project, home=args.home, timeout=5)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (AutomationUnavailable, ValueError) as exc:
        parser.exit(1, str(exc) + '\n')


if __name__ == '__main__':
    main()
