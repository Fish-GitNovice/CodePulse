"""Alternative reads require ordered, authorized and current evidence."""
import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from codepulse.acceptance import ArtifactContract
from codepulse.agent import Agent
from codepulse.agent.iteration_request import dispatch_projection
from codepulse.llm import ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.tool import Result, new_default_registry
from codepulse.verification import CompletionTracker


@pytest.mark.parametrize("case", [
    "valid", "early", "stale", "denied", "truncated", "reappeared", "unmapped", "unaccepted",
    "restored", "other", "archived", "wrong_missing",
])
def test_read_substitution(tmp_path, case):
    registry = new_default_registry(tmp_path)
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "prefs", sandbox=registry.sandbox)
    agent = Agent(SimpleNamespace(model="offline", name="offline", context_window=65536),
                  registry, cwd=str(tmp_path), permission_engine=engine)
    tracker = CompletionTracker(tmp_path)
    path = tmp_path / "secondary"
    path.write_bytes(b"abc")
    alt = "other" if case == "other" else "secondary"
    checksum = hashlib.sha256(b"abc").hexdigest()
    result = Result("abc", file_snapshot=(str(tmp_path / alt), "abc"), data_version="1:3:" + checksum,
                    truncated=case == "truncated", archive_path="stored" if case == "archived" else "")

    def observe_read():
        tracker.observe(ToolCallComplete("r", "read", {"path": alt}), result, read_only=True)
        tracker.record_source_read(result)

    if case == "early":
        observe_read()
    code = "permission_denied" if case == "denied" else "file_not_found"
    tracker.observe(ToolCallComplete("f", "read", {"path": "primary"}), Result("failed", True, code), read_only=True)
    if case != "early":
        observe_read()
    if case == "restored":
        tracker.invalidate_restored_evidence()
    if case == "stale":
        path.write_bytes(b"def")
    if case == "reappeared":
        (tmp_path / "primary").write_bytes(b"abc")
    pairs = (("different" if case == "wrong_missing" else "primary", "secondary"),)
    contract = ArtifactContract("review", ("secondary",), lambda _: case != "unaccepted",
                                () if case == "unmapped" else pairs)
    tracker.assess_contract(agent, contract)
    report = tracker.assessment()
    assert bool(report["failed_operations"]) == (case != "valid")
    if case == "valid":
        assert report["acceptance"]["recovered_reads"][str(tmp_path / "primary")]["tool_id"] == "f"
        path.write_bytes(b"changed")
        tracker.assess_contract(agent, contract)
        assert tracker.assessment()["failed_operations"]


def test_projection_dispatched_before_inline_work():
    async def check():
        started = asyncio.Event()

        async def worker():
            started.set()

        task = asyncio.create_task(worker())
        await dispatch_projection()
        assert started.is_set()
        await task

    asyncio.run(check())
