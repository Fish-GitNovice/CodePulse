"""Explicit user controls; mutations never require a model round trip."""
import asyncio
import json

from ..automation.client import call


async def handle_schedules(ui, arguments=''):
    parts = arguments.split()
    try:
        if parts and parts[0] in {'pause', 'resume', 'delete', 'run_now', 'continue_run'} and len(parts) == 2:
            result = await asyncio.to_thread(call, 'schedule', ui.cwd(), {'action': parts[0], 'task_id': parts[1]})
        elif not parts or len(parts) == 1:
            result = await asyncio.to_thread(call, 'schedule_list', ui.cwd(), {'task_id': parts[0]} if parts else {})
        else:
            ui.error('用法：/schedules [任务ID] 或 /schedules pause|resume|delete|run_now|continue_run <任务ID>')
            return
        ui.println(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as exc:
        ui.error(str(exc))
