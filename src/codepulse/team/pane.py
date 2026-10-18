"""终端 pane 后端。任务文本只写邮箱，不拼入 shell 命令。"""
from __future__ import annotations

import asyncio
import os
import shlex
import sys


async def command(*argv: str) -> str:
    process = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(process.communicate(), 15)
    except BaseException:
        process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise RuntimeError(err.decode(errors="replace").strip() or f"{argv[0]} exited {process.returncode}")
    return out.decode(errors="replace").strip()


async def spawn_pane(team, member, root) -> str:
    # 队员进程会写自己的会话档案。作用域必须跟着发起方走，否则桌面端派出的
    # 队员会把会话落进终端目录，出现在终端的 `/resume` 列表里。
    from .. import sessions

    argv = [
        sys.executable, "-m", "codepulse", "--teammate",
        "--project", str(root),
        "--team", team.name,
        "--member", member.name,
        "--client", sessions.current_client(),
    ]
    if member.backend_type == "tmux":
        if os.environ.get("TMUX"):
            return await command("tmux", "split-window", "-h", "-d", "-P", "-F", "#{pane_id}", "-c", str(root), "--", *argv)
        return await command("tmux", "new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "codepulse-" + member.agent_id, "-c", str(root), "--", *argv)
    if member.backend_type == "iterm2":
        output = await command("it2", "session", "split", "-v")
        pane_id = output.split()[-1]
        try:
            await command("it2", "session", "run", "-s", pane_id, shlex.join(argv))
        except BaseException:
            await command("it2", "session", "close", "-f", "-s", pane_id)
            raise
        return pane_id
    raise ValueError("未知 pane 后端")


async def wake_pane(member) -> None:
    if not member.pane_id:
        raise ValueError("队员没有有效的 pane ID")
    if member.backend_type == "tmux":
        await command("tmux", "send-keys", "-t", member.pane_id, "Enter")
    elif member.backend_type == "iterm2":
        await command("it2", "session", "send", "-s", member.pane_id, "\n")


async def kill_pane(member) -> None:
    if not member.pane_id:
        return
    try:
        if member.backend_type == "tmux":
            await command("tmux", "kill-pane", "-t", member.pane_id)
        elif member.backend_type == "iterm2":
            await command("it2", "session", "close", "-f", "-s", member.pane_id)
    except RuntimeError as exc:
        if not any(text in str(exc).lower() for text in ("can't find pane", "no server running", "not found", "no such session")):
            raise
