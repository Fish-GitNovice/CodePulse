"""Offline checkpoint benchmark, matching the original audit's message sizes."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from codepulse.conversation import Conversation
from codepulse.filehistory import FileHistory
from codepulse.memory.manager import atomic_write


def sample(root, turns):
    history = FileHistory(root, f"bench-{turns}")
    conv = Conversation()
    written = 0
    def counted(path, text):
        nonlocal written
        written += len(text.encode("utf-8"))
        atomic_write(path, text)
    started = time.perf_counter()
    with patch("codepulse.filehistory.atomic_write", counted), patch("codepulse.checkpoint_store.atomic_write", counted):
        for i in range(turns):
            stamp = time.perf_counter()
            history.make_snapshot(conv.messages(), f"turn {i}")
            last_ms = (time.perf_counter() - stamp) * 1000
            conv.add_user("u" * 8000)
            conv.add_assistant("a" * 8000)
    return {"turns": turns, "seconds": round(time.perf_counter() - started, 3),
            "last_snapshot_ms": round(last_ms, 3),
            "checkpoint_index_bytes": (history.directory / "checkpoints.json").stat().st_size,
            "total_storage_bytes": sum(p.stat().st_size for p in history.directory.rglob("*") if p.is_file()),
            "cumulative_bytes_written": written}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="codepulse-checkpoint-bench-") as directory:
        result = [sample(Path(directory), turns) for turns in (10, 20, 40)]
    text = json.dumps(result, indent=2)
    print(text)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
