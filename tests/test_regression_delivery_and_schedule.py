import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest


@pytest.mark.parametrize(
    "case",
    [
        "manual_changed",
        "manual_legacy_changed",
        "manual_legacy_ok",
        "manual_ok",
        "scheduled_changed",
        "delete_db_busy",
        "pause_db_busy",
        "manual_paused",
    ],
)
def test_automation(tmp_path, monkeypatch, case):
    import sqlite3

    from codepulse.automation.runner import run_task
    from codepulse.automation.server import AutomationService

    service = AutomationService(tmp_path / "service")
    service.scheduler.start(paused=True)

    def schedule(**kwargs):
        return service.dispatch("schedule", tmp_path, kwargs)

    try:
        task = schedule(
            action="create",
            kind="reminder",
            name="清点",
            prompt="A 组库存",
            notifications="none",
            timezone="Asia/Shanghai",
            trigger="interval",
            seconds=120,
        )["task"]
        tid = task["id"]
        if case.startswith("manual_legacy"):
            prior = dict(task["spec"])
            prior.pop("revision")
            service.store.put(tid, str(tmp_path), prior)
        first = service.scheduler.get_job(tid)
        assert first.next_run_time is not None
        if case.endswith("db_busy"):
            key = case.split("_")[0]

            def fail(*args, **kwargs):
                raise sqlite3.OperationalError("local test: database is locked")

            monkeypatch.setattr(service.store, "delete" if key == "delete" else "state", fail)
            with pytest.raises(sqlite3.OperationalError):
                schedule(action=key, task_id=tid)
            view = service.dispatch("schedule_list", tmp_path, dict(task_id=tid))["tasks"][0]
            actual = service.scheduler.get_job(tid)
            assert view["state"] == "active" and actual and actual.next_run_time
            return
        if case == "manual_paused":
            schedule(action="pause", task_id=tid)
        if case.startswith("manual"):
            reply = schedule(action="run_now", task_id=tid)
            assert reply["task"]["spec"]["prompt"] == "A 组库存"
            job = next(j for j in service.scheduler.get_jobs() if ":manual:run:" in j.id)
        else:
            job = first
        if case.endswith("changed"):
            schedule(action="update", task_id=tid, prompt="B 组订单")
        assert job.func is run_task
        if ":manual:" in job.id:
            service.scheduler.remove_job(job.id)  # one-shot dequeued
        job.func(*job.args, **job.kwargs)
        runs = service.store.runs(str(tmp_path), tid)
        results = [r["result"] for r in runs]
        if case.endswith("changed"):
            assert results == []
        else:
            assert results == ["A 组库存"]
    finally:
        service.close()


def test_history_limit(tmp_path):
    from codepulse.automation.store import Store

    store = Store(tmp_path)
    tid = "a" * 32
    store.put(tid, str(tmp_path), dict(name="日报", kind="agent", prompt="输出日报"))
    rid = store.begin(store.get(tid))
    text = "数据" * 16001 + "\n执行记录：" + rid + "\n验收状态：needs_attention\n未完成：剩余 2 项"
    store.finish(rid, "needs_attention", text)
    r = store.runs(str(tmp_path), tid)[0]
    assert r["result"] == text or r.get("truncated") or "截断" in r["result"]


@pytest.mark.parametrize("case", ["invalid_csv", "valid_csv", "valid_jsonl", "ordinary_jsonl", "broken_jsonl"])
def test_validate_text(tmp_path, case):
    from codepulse.documents.document_validation import validate_file
    from codepulse.tool.files import ReadFile
    from codepulse.verification import file_verification

    suffix = case.split("_")[-1]
    p = tmp_path / ("records." + suffix)
    if suffix == "csv":
        p.write_text('id,message\n1,"unfinished\n2,data\n' + ('"\n' if case == "valid_csv" else ""), encoding="utf-8")
        parsed = ReadFile._count_rows(p)
        assert parsed.is_error == (case == "invalid_csv")
    else:
        line = json.dumps({"line": "上\u2028下" if case == "valid_jsonl" else "普通"}, ensure_ascii=False)
        assert json.loads(line)
        p.write_text(line + ("\n{" if case == "broken_jsonl" else "\n"), encoding="utf-8")
    r = validate_file(p)
    verdict = file_verification(r)["status"]
    assert verdict == ("failed" if case in ("invalid_csv", "broken_jsonl") else "passed")


@pytest.mark.parametrize("case", ["live", "ordinary", "corrupt", "revalidate", "redeliver_large", "automation"])
def test_artifacts(tmp_path, case):
    from codepulse.agent.context import active_agent
    from codepulse.artifacts import (
        MAX_ARTIFACT_SNAPSHOT_BYTES,
        artifact_snapshot,
        history_artifact_records,
        resolve_artifact_source,
    )
    from codepulse.automation.store import Store
    from codepulse.compact import SessionRuntime
    from codepulse.conversation import Conversation
    from codepulse.llm import ToolUseBlock
    from codepulse.permission import PermissionEngine
    from codepulse.tool import new_default_registry

    f = tmp_path / "report.json"
    sid = "monthly"
    ctx = Conversation()
    ctx.add_user("生成项目月报")
    reg = new_default_registry(tmp_path)
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", sandbox=reg.sandbox, user_dir=tmp_path / "rules")
    agent = NS(
        registry=reg,
        context_manager=NS(runtime=SessionRuntime(tmp_path, sid)),
        permission_engine=engine,
        _tool_allowed=lambda _: True,
        tool_filter=None,
    )

    async def tool(name, id):
        args = {"path": str(f)}
        with active_agent(agent, ctx):
            result = await reg.execute(name, args)
        ctx.add_assistant("", [ToolUseBlock(id, name, args)])
        ctx.add_tool_result(id, result.content, result.is_error)
        return result

    original = b'{"month":1}' if case != "revalidate" else b"{broken"
    f.write_bytes(original)
    result = asyncio.run(tool("deliver", "d1"))
    assert result.is_error == (case == "revalidate"), result.content[:140]
    record = history_artifact_records(ctx.history, tmp_path)[0]
    assert record.snapshot and record.snapshot.path.read_bytes() == original
    if case == "automation":
        store = Store(tmp_path / "scheduled")
        tid = "a" * 32
        store.put(tid, str(tmp_path), dict(name="月报", kind="agent", prompt="月报"))
        rid = store.begin(store.get(tid))
        store.finish(
            rid,
            "completed",
            "ok",
            [rec.to_dict() for rec in history_artifact_records(ctx.history, tmp_path)],
        )
        item = store.runs(str(tmp_path), tid)[0]["artifacts"][0]
        f.write_bytes(b'{"month":2}')
        assert Path(item["path"]) == f
        effective, saved = resolve_artifact_source(f, artifact_snapshot(item), workspace_root=tmp_path)
        assert saved and effective.read_bytes() == original
        return
    if case != "live":
        f.write_bytes(b'{"month":2}')
    if case == "corrupt":
        record.snapshot.path.write_bytes(b'{"month":9}')
    if case == "revalidate":
        result = asyncio.run(tool("validate_file", "d2"))
        assert not result.is_error
    if case == "redeliver_large":
        f.write_bytes(b'{"month":3}' + b" " * MAX_ARTIFACT_SNAPSHOT_BYTES)
        result = asyncio.run(tool("deliver", "d2"))
        assert not result.is_error and "snapshot" not in json.loads(result.content)
    record = history_artifact_records(ctx.history, tmp_path)[0]
    effective, is_copy = resolve_artifact_source(f, record.snapshot)
    data = effective.read_bytes()
    if case == "revalidate":
        assert not (data == original and record.note == "文件检查通过")
    elif case == "redeliver_large":
        assert len(data) == f.stat().st_size and data[:11] == b'{"month":3}'
    elif case == "corrupt":
        assert not (is_copy and data != original)
    else:
        assert data == original


def test_multifile_verdict_checks_both_path_and_content(tmp_path):
    from codepulse.artifacts import verification_matches

    checks = [
        {"kind": "file", "evidence": {"path": "first.txt", "content_sha256": "a" * 64}},
        {"kind": "file", "evidence": {"path": "second.txt", "content_sha256": "b" * 64}},
    ]
    report = json.dumps({"checks": checks})
    path = tmp_path / "first.txt"
    assert not verification_matches(report, path, None, digest="b" * 64, root=tmp_path)
    assert verification_matches(report, path, None, digest="a" * 64, root=tmp_path)
