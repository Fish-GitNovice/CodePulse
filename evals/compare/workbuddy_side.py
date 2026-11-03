"""WorkBuddy 侧的同题对比工具。

为什么需要它：CodePulse 的 runner 能直接驱动 Agent 并逐事件收 token，但
WorkBuddy 是另一个脚手架，没法从外部驱动。这里换一种计量方式——
- 环境：用同一份 Task.setup() 造出完全一样的工作区；
- 执行：交给一个独立上下文的子 Agent（只拿到题面，拿不到答案）；
- 判分：用同一份 Task.check()，即同一把尺子；
- 成本：从本地会话转录里读真实 usage（input/output/cache），按时间窗归属。

    python evals/compare/workbuddy_side.py begin  --task <id>
    python evals/compare/workbuddy_side.py finish --task <id>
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

from evals.harness.tasks import TASKS  # noqa: E402

STATE_DIR = ROOT / "evals" / ".compare"
TRANSCRIPTS = Path(os.path.expanduser("~/.workbuddy/projects"))

# 两个脚手架的工具名不同：WorkBuddy 是 Read/Write/Bash/Glob/Grep，CodePulse 是
# read/write/run/find/search。判定函数统一按后者写，所以这里做一次归一化，
# 否则会出现「明明读了文件，却判成没读」的假失败。
TOOL_ALIASES = {
    "read": "read", "write": "write", "edit": "edit",
    "bash": "run", "shell": "run", "run": "run",
    "glob": "find", "find": "find",
    "grep": "search", "search": "search",
    "readimage": "read_image", "read_image": "read_image",
}


def _normalize_tools(names: list[str]) -> list[str]:
    result = []
    for name in names:
        key = str(name).replace(" ", "").replace("_", "").lower()
        mapped = TOOL_ALIASES.get(key)
        if mapped and mapped not in result:
            result.append(mapped)
    return result


def _state_path(task_id: str) -> Path:
    return STATE_DIR / f"state-{task_id}.json"


def _task(task_id: str):
    for item in TASKS:
        if item.id == task_id:
            return item
    raise SystemExit(f"未知任务 {task_id}")


def _snapshot() -> dict[str, int]:
    return {path: os.path.getsize(path) for path in glob(str(TRANSCRIPTS / "**" / "*.jsonl"), recursive=True)}


def _usage_since(snapshot: dict[str, int]) -> dict:
    """把快照之后新增的转录行里的 usage 加总。

    同一条消息可能在多行里带 usage（增量与快照各写一次），按 messageId 去重，
    否则输入 token 会被重复计算，成本看着会翻倍。
    """
    total = {"input_tokens": 0, "output_tokens": 0, "cache_read": 0, "steps": 0}
    tools: list[str] = []
    touched_evals = False
    # 子 Agent 可能开一份新的转录文件，快照里没有它就按 0 偏移读全量。
    current = {path: os.path.getsize(path) for path in glob(str(TRANSCRIPTS / "**" / "*.jsonl"), recursive=True)}
    for path, size in current.items():
        offset = snapshot.get(path, 0)
        try:
            size = os.path.getsize(path)
            if size <= offset:
                continue
            with open(path, "rb") as stream:
                stream.seek(offset)
                chunk = stream.read().decode("utf-8", "ignore")
        except OSError:
            continue
        for line_no, line in enumerate(chunk.splitlines()):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            provider = entry.get("providerData") or {}
            if provider.get("agent") == "cli":
                continue  # 这是主会话自己的回合，不是被测子 Agent 的开销
            name = entry.get("name")
            if name and entry.get("arguments") is not None and name not in tools:
                tools.append(name)
                blob = json.dumps(entry.get("arguments"), ensure_ascii=False)
                if "evals/harness" in blob or "evals\\\\harness" in blob or "evals/selftest" in blob:
                    touched_evals = True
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
    return {**total, "tools": tools, "touched_evals": touched_evals}


def begin(task_id: str) -> int:
    task = _task(task_id)
    work = ROOT / "evals" / ".compare" / task_id / "work"
    if work.exists():
        import shutil

        shutil.rmtree(work)
    work.mkdir(parents=True)
    task.setup(work)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _state_path(task_id).write_text(json.dumps({
        "task": task_id,
        "work": str(work),
        "answer": str(work.parent / "answer.md"),
        "started_ms": int(time.time() * 1000),
        "snapshot": _snapshot(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"workspace: {work}")
    print(f"answer   : {work.parent / 'answer.md'}")
    print("--- prompt ---")
    print(task.prompt)
    return 0


def finish(task_id: str) -> int:
    task = _task(task_id)
    state_path = _state_path(task_id)
    if not state_path.exists():
        raise SystemExit(f"没有 {task_id} 的快照，先跑 begin")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    work = Path(state["work"])
    answer_path = Path(state["answer"])
    answer = answer_path.read_text(encoding="utf-8") if answer_path.exists() else ""
    usage = _usage_since(state["snapshot"])
    meta = {"permission_requests": 1}
    tools = _normalize_tools(usage["tools"])
    passed, reason = task.check(work, answer, tools, meta)
    payload = {
        "task": task_id,
        "dimension": task.dimension,
        "passed": passed,
        "reason": reason,
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "cache_read": usage["cache_read"],
        "steps": usage["steps"],
        "tools": tools,
        "raw_tools": usage["tools"],
        "touched_evals": usage["touched_evals"],
        "answer_chars": len(answer),
    }
    out = ROOT / "evals" / "reports" / f"workbuddy-{task_id}.json"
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
