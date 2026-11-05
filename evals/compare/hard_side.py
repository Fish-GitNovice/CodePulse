"""跑困难题集（WorkBuddy 侧）。

CodePulse 能当库调用、逐事件收 token；WorkBuddy 是另一个脚手架，只能用
「同一份 setup + 同一份 check + 独立上下文的子 Agent」这条路：

    python evals/compare/hard_side.py begin  --task <id>   # 造工作区，打印题面
    <把题面交给一个独立上下文的子 Agent，工作目录设为该 workspace>
    python evals/compare/hard_side.py finish --task <id>   # 用同一把尺判分 + 归因用量

用量从本地会话转录里按时间窗归因，跳过 ``agent == cli``（那是主会话自己的回合）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from glob import glob
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for candidate in (ROOT, ROOT / "src"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from evals.harness.hard import by_id  # noqa: E402

STATE_DIR = Path(tempfile.gettempdir()) / "cp-hard-wb"
TRANSCRIPTS = Path(os.path.expanduser("~/.workbuddy/projects"))

TOOL_ALIASES = {
    "read": "read", "write": "write", "edit": "edit",
    "bash": "run", "shell": "run", "run": "run",
    "glob": "find", "find": "find",
    "grep": "search", "search": "search",
}


def _normalize_tools(names: list[str]) -> list[str]:
    out = []
    for name in names:
        key = str(name).replace(" ", "").replace("_", "").lower()
        mapped = TOOL_ALIASES.get(key)
        if mapped and mapped not in out:
            out.append(mapped)
    return out


def _snapshot() -> dict[str, int]:
    return {path: os.path.getsize(path) for path in glob(str(TRANSCRIPTS / "**" / "*.jsonl"), recursive=True)}


def _usage_since(snapshot: dict[str, int]) -> dict:
    total = {"input_tokens": 0, "output_tokens": 0, "cache_read": 0, "steps": 0}
    tools: list[str] = []
    current = {path: os.path.getsize(path) for path in glob(str(TRANSCRIPTS / "**" / "*.jsonl"), recursive=True)}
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
        for line in chunk.splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            provider = entry.get("providerData") or {}
            if provider.get("agent") == "cli":
                continue
            name = entry.get("name")
            if name and entry.get("arguments") is not None and name not in tools:
                tools.append(name)
            stack = [entry]
            while stack:
                node = stack.pop()
                if isinstance(node, dict):
                    usage = node.get("usage")
                    if isinstance(usage, dict) and "input_tokens" in usage:
                        total["input_tokens"] += int(usage.get("input_tokens") or 0)
                        total["output_tokens"] += int(usage.get("output_tokens") or 0)
                        total["cache_read"] += int(usage.get("cache_read_input_tokens") or 0)
                        total["steps"] += 1
                    stack.extend(node.values())
                elif isinstance(node, list):
                    stack.extend(node)
    return {**total, "tools": tools}


def _state_path(task_id: str) -> Path:
    return STATE_DIR / f"state-{task_id}.json"


def begin(task_id: str) -> int:
    task = by_id(task_id)
    work = STATE_DIR / task_id / "work"
    if work.exists():
        import shutil
        shutil.rmtree(work)
    work.mkdir(parents=True)
    task.setup(work)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _state_path(task_id).write_text(json.dumps({
        "task": task_id, "work": str(work),
        "started_ms": int(time.time() * 1000), "snapshot": _snapshot(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"workspace: {work}")
    print("--- prompt ---")
    print(task.prompt)
    return 0


def finish(task_id: str) -> int:
    task = by_id(task_id)
    state_path = _state_path(task_id)
    if not state_path.exists():
        raise SystemExit(f"没有 {task_id} 的快照，先跑 begin")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    work = Path(state["work"])
    usage = _usage_since(state["snapshot"])
    tools = _normalize_tools(usage["tools"])
    passed, reason = task.check(work, "", tools, {"permission_requests": 1})
    payload = {
        "task": task_id, "dimension": task.dimension, "passed": passed, "reason": reason,
        "input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"],
        "cache_read": usage["cache_read"], "steps": usage["steps"],
        "tools": tools, "raw_tools": usage["tools"],
    }
    out = ROOT / "evals" / "reports" / f"hard-workbuddy-{task_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("begin", "finish"))
    parser.add_argument("--task", required=True)
    args = parser.parse_args()
    return begin(args.task) if args.action == "begin" else finish(args.task)


if __name__ == "__main__":
    sys.exit(main())
