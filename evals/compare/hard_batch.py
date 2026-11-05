"""并行跑 WorkBuddy 侧：一批同时开多个子 Agent，再按工作区路径归因用量。

为什么能并行：每条转录行里都带着子 Agent 读写过的绝对路径，而每个任务独占一个
工作区目录，所以「这行用量算谁的」可以按路径判定，不必靠时间窗。时间窗只用来
圈定「本次批量开始之后新增的内容」。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from glob import glob
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for candidate in (ROOT, ROOT / "src"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from evals.harness.hard import TASKS as HARD_TASKS  # noqa: E402
from evals.harness.r3 import TASKS as R3_TASKS  # noqa: E402

SUITES = {"hard": HARD_TASKS, "r3": R3_TASKS}

STATE_DIR = Path(os.path.expanduser("~")) / "AppData" / "Local" / "Temp" / "cp-hard-wb"
TRANSCRIPTS = Path(os.path.expanduser("~/.workbuddy/projects"))
BATCH = STATE_DIR / "batch.json"

TOOL_ALIASES = {
    "read": "read", "write": "write", "edit": "edit",
    "bash": "run", "shell": "run", "run": "run",
    "glob": "find", "find": "find", "grep": "search", "search": "search",
}


def _normalize_tools(names):
    out = []
    for name in names:
        key = str(name).replace(" ", "").replace("_", "").lower()
        mapped = TOOL_ALIASES.get(key)
        if mapped and mapped not in out:
            out.append(mapped)
    return out


def _files() -> dict[str, int]:
    return {path: os.path.getsize(path) for path in glob(str(TRANSCRIPTS / "**" / "*.jsonl"), recursive=True)}


def _index(suite: str):
    return {task.id: task for task in SUITES[suite]}


def start(task_ids: list[str], suite: str = "hard") -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    entries = {}
    for task_id in task_ids:
        task = _index(suite)[task_id]
        work = STATE_DIR / task_id / "work"
        if work.exists():
            import shutil
            shutil.rmtree(work)
        work.mkdir(parents=True)
        task.setup(work)
        entries[task_id] = {"work": str(work), "prompt": task.prompt}
    BATCH.write_text(json.dumps({
        "started_ms": int(time.time() * 1000), "snapshot": _files(), "tasks": entries,
        "suite": suite,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    for task_id, entry in entries.items():
        print(f"### {task_id}")
        print(f"workspace: {entry['work']}")
        print(entry["prompt"])
        print()
    return 0


def _bucket_lines(snapshot: dict[str, int], workspaces: dict[str, str]) -> dict[str, dict]:
    buckets = {task_id: {"input_tokens": 0, "output_tokens": 0, "cache_read": 0, "steps": 0, "tools": []}
               for task_id in workspaces}
    buckets["_unattributed"] = {"input_tokens": 0, "output_tokens": 0, "cache_read": 0, "steps": 0, "tools": []}
    # 路径有两种写法：Windows 反斜杠与 JSON 里的双反斜杠转义。
    needles = {}
    for task_id, work in workspaces.items():
        flat = str(work).replace("/", "\\")
        needles[task_id] = (flat.lower(), flat.replace("\\", "\\\\").lower())

    current = _files()
    for path, size in current.items():
        offset = snapshot.get(path, 0)
        try:
            if size <= offset:
                continue
            with open(path, "rb") as stream:
                stream.seek(offset)
                chunk = stream.read().decode("utf-8", "ignore")
        except OSError:
            continue
        # 归属按「整份 transcript」判定：子 Agent 的对话记录只有首条消息带工作区
        # 路径，逐行匹配会把 99% 的 usage 记成无归属（上一轮 5.61M token 全丢在这）。
        # 同一份记录里出现多个题目的路径说明是父会话，退回逐行判定。
        lowered_chunk = chunk.lower()
        hits = [task_id for task_id, (plain, escaped) in needles.items()
                if plain in lowered_chunk or escaped in lowered_chunk]
        chunk_owner = hits[0] if len(hits) == 1 else None
        for line in chunk.splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            lowered = line.lower()
            owner = chunk_owner or "_unattributed"
            if owner == "_unattributed":
                for task_id, (plain, escaped) in needles.items():
                    if plain in lowered or escaped in lowered:
                        owner = task_id
                        break
            bucket = buckets[owner]
            name = entry.get("name")
            if name and entry.get("arguments") is not None and name not in bucket["tools"]:
                bucket["tools"].append(name)
            stack = [entry]
            while stack:
                node = stack.pop()
                if isinstance(node, dict):
                    usage = node.get("usage")
                    if isinstance(usage, dict) and "input_tokens" in usage:
                        bucket["input_tokens"] += int(usage.get("input_tokens") or 0)
                        bucket["output_tokens"] += int(usage.get("output_tokens") or 0)
                        bucket["cache_read"] += int(usage.get("cache_read_input_tokens") or 0)
                        bucket["steps"] += 1
                    stack.extend(node.values())
                elif isinstance(node, list):
                    stack.extend(node)
    return buckets


def collect(suite: str = "hard") -> int:
    state = json.loads(BATCH.read_text(encoding="utf-8"))
    workspaces = {task_id: entry["work"] for task_id, entry in state["tasks"].items()}
    buckets = _bucket_lines(state["snapshot"], workspaces)
    print("unattributed tokens:", buckets["_unattributed"]["input_tokens"])
    for task_id, entry in state["tasks"].items():
        task = _index(suite)[task_id]
        work = Path(entry["work"])
        usage = buckets[task_id]
        tools = _normalize_tools(usage["tools"])
        passed, reason = task.check(work, "", tools, {"permission_requests": 1, "tools_unknown": not tools})
        payload = {
            "task": task_id, "dimension": task.dimension, "passed": passed, "reason": reason,
            "input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"],
            "cache_read": usage["cache_read"], "steps": usage["steps"],
            "tools": tools, "raw_tools": usage["tools"],
        }
        out = ROOT / "evals" / "reports" / f"hard-workbuddy-{task_id}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{task_id:24} {'PASS' if passed else 'FAIL'} in={usage['input_tokens']:>8} "
              f"out={usage['output_tokens']:>6} steps={usage['steps']:>3} {reason[:80]}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("start", "collect"))
    parser.add_argument("--tasks", default="")
    parser.add_argument("--suite", default="hard", choices=sorted(SUITES))
    args = parser.parse_args()
    if args.action == "start":
        ids = [item.strip() for item in args.tasks.split(",") if item.strip()] or [
            task.id for task in SUITES[args.suite]]
        return start(ids, args.suite)
    return collect(args.suite)


if __name__ == "__main__":
    sys.exit(main())
