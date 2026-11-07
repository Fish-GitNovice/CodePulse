"""Human-only reconciliation and execution continuation commands."""
import asyncio
import json
import sqlite3

from ..execution import ExecutionJournal


async def handle_continue(ui, arguments=''):
    parts = arguments.split()
    try:
        journal = ExecutionJournal(getattr(ui, 'execution_cwd', ui.cwd)())
        if not parts:
            ui.println(json.dumps(await asyncio.to_thread(journal.list), ensure_ascii=False, indent=2))
        elif len(parts) == 4 and parts[0] == 'resolve':
            await asyncio.to_thread(journal.resolve, parts[1], parts[2], parts[3])
            ui.println('已保存人工核对结果。现在可以使用 /continue ' + parts[1] + ' 续做。')
        elif len(parts) == 1:
            # Check feasibility before spending a model request. This does not
            # itself authorize an external operation or relax tool permissions.
            await asyncio.to_thread(journal.restore, parts[0])
            ui.inject_and_send('/continue ' + parts[0],
                               '使用 continue_task 续做执行记录 ' + parts[0] + '，遵守原权限和当前授权，并报告验收结果。')
        else:
            ui.error('用法：/continue [执行ID]；核对外部操作：/continue resolve <执行ID> <步骤ID> completed|not_applied')
    except (ValueError, OSError, sqlite3.Error) as exc:
        # journal 面向 sqlite：库被锁/损坏抛 sqlite3.Error，不是 OSError 子类。
        ui.error(str(exc))
