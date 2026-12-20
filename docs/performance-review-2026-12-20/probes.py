"""CodePulse 审查复现。只在新建的临时项目上操作，输出观察值，修复后可再次比较。"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

from codepulse import sessions as s
from codepulse.llm import Message, ToolUseBlock
from codepulse.conversation import Conversation
from codepulse.session.controller import SessionController


def probe_files(d):
    from codepulse.filehistory import FileHistory
    from unittest.mock import patch

    p = Path(d) / "file.txt"
    p.write_bytes(b"VER1")
    f = FileHistory(d, "index")
    f.make_snapshot([], "x")
    f.track_edit("file.txt")
    idx = f.directory / "checkpoints.json"
    print("before", len(list(f.directory.glob("*.bak"))))
    idx.write_text("{", encoding="utf8")
    FileHistory(d, "index")
    print("after unreadable index", len(list(f.directory.glob("*.bak"))), idx.read_text()[:120])
    g = FileHistory(d, "stat")
    g.track_edit("file.txt")
    original = Path.stat

    def deny(self, *args, **kwargs):
        if self.name == "file.txt":
            raise PermissionError("simulated")
        return original(self, *args, **kwargs)

    with patch.object(Path, "stat", deny):
        g.make_snapshot([], "transient")
    print("after stat error", g.snapshots[0].backups)
    g.rewind(0)
    print("exists after rewind?", p.exists())
    p.write_bytes(b"VER1")
    h = FileHistory(d, "time")
    h.track_edit("file.txt")
    st = p.stat()
    p.write_bytes(b"VER2")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    h.make_snapshot([], "expected VER2")
    p.write_bytes(b"VER3")
    h.rewind(0)
    print("expected VER2, restored", p.read_bytes())


def probe_resume(d):
    a = Message(role="user", content="A")
    b = Message(role="assistant", content="B", tool_uses=[ToolUseBlock("t", "read", {"path": "x"}, '{"path":"x"}')])
    with s.Writer(d, "crash") as w:
        w.append(a)
        w.append(b)
    m, conv = s.load_session(d, "crash")
    print("first", len(conv.history), m.preview)
    c = SessionController(d)
    c.bind(d, conv, "crash", synced=True)
    c.conversation.add_user("C")
    c.conversation.add_assistant("D")
    c.save()
    c.close()
    print("in memory", [x.content for x in conv.history])
    print(
        "on disk", [json.loads(l).get("content") for l in s.get_session_file_path(d, "crash").read_text().splitlines()]
    )
    print("reload", [x.content for x in s.load_session(d, "crash")[1].history])
    s.save_session(d, "save", Conversation([a, b]))
    print("save_session hot", [x.content for x in s.load_session(d, "save")[1].history])
    os.environ["CODEPULSE_CACHE_DIR"] = d + "/cold"
    for k in ["crash", "save"]:
        print("cold", k, [x.content for x in s.load_session(d, k)[1].history])


def probe_usage(d):
    from codepulse import usage_stats as u

    with s.Writer(d, "test", model="demo") as w:
        w.append(Message(role="user", content="First"))
        w.save_stats(usage=(100, 10, 10, 0))
    p = [(Path(d), "demo")]
    r = u.scan_usage_dataset(p)
    s.rename_session(d, "test", "New Title")
    r2 = u.scan_usage_dataset(
        p, cached_dataset=r.dataset, cached_fingerprint=r.fingerprint, session_cache=r.session_cache
    )
    print("rename", s.load_session(d, "test")[0].title, list(r2.dataset.session_titles.values()), r2.changed)
    q = s.get_session_file_path(d, "test").parent / "requests.jsonl"
    q.write_text(
        json.dumps(
            dict(event="response", time=time.time(), model="m", usage_available=True, input_tokens=10, output_tokens=2)
        )
        + "\n"
        + json.dumps(dict(event="response", time=time.time(), model="m", usage_available=False))
        + "\n"
    )
    print("2 successful responses, 1 has usage", sum(e.requests for e in u.scan_usage_dataset(p).dataset.events))
    s.list_sessions(d)
    print(
        "live",
        [
            (x.title, x.message_count, x.preview)
            for x in s.list_sessions(
                d, live={"test": [Message(role="user", content="X"), Message(role="assistant", content="unsaved")]}
            )
        ],
    )
    print("no live", [(x.title, x.message_count, x.preview) for x in s.list_sessions(d)])
    print("disk", s.load_session(d, "test")[0].message_count)


def probe_stream(d):
    from codepulse.stream_contract import initialState, reduce
    from codepulse.stream.adapt import adapt
    from codepulse.desktop.chat.desktop_stream import StreamRenderer
    from types import SimpleNamespace

    x = SimpleNamespace(
        _pending_ids=set(),
        _pending_events=[],
        state=initialState,
        replaying_history=False,
        requesting=SimpleNamespace(stop=lambda: None),
        timer=SimpleNamespace(isActive=lambda: True),
    )
    a = {"t": "text.delta", "text": "a"}
    b = {"t": "text.delta", "text": "b"}
    for e in [a, b]:
        StreamRenderer.apply(x, e)
    StreamRenderer._drain_pending(x)
    print("batched", x.state.blocks[0].buf)
    StreamRenderer.apply(x, a)
    StreamRenderer._drain_pending(x)
    print("redelivery", x.state.blocks[0].buf)
    ev = adapt(
        {"method": "process/exited", "params": {"processHandle": "p", "exitCode": 1, "stderr": "failed"}}, initialState
    )
    state = initialState
    for event in ev:
        state = reduce(state, event)
    print("exit with no delta", state.blocks)
    end = reduce(initialState, {"t": "turn.end", "reason": "interrupted"})
    print(
        "late start",
        reduce(end, {"t": "tool.start", "id": "t", "title": "T", "kind": "execute", "status": "in_progress"}),
    )


def probe_automation(d):
    from codepulse.automation.store import Store
    from codepulse.automation.runner import run_task

    home = Path(d) / "sched"
    st = Store(home)
    st.put(
        "id",
        d,
        dict(name="x", kind="reminder", prompt="test", notifications="none", revision="r", trigger="date"),
        state="paused",
    )
    run_task(str(home), "id", scheduled=True, revision="r")
    print("paused", st.get("id")["state"], [v["status"] for v in st.runs(d)])


def probe_search(d):
    from codepulse.tool import search as se

    root = Path(d) / "src"
    root.mkdir()
    (root / "level").mkdir()
    (root / "level" / "file.py").write_text("needle", encoding="utf8")
    (root / "a.py").write_text("needle \ufffd", encoding="utf8")
    (root / "b.py").write_text("needle", encoding="utf8")
    print("rg available", bool(se._rg_executable()))
    for glob in ["*.py", "c.py"]:
        if glob == "c.py":
            (root / "c.py").write_text("needle" + " " * (se.MAX_CONTENT + 1), encoding="utf8")
        args = dict(path=str(root), base=str(root), pattern="needle", glob=glob)
        print("py", glob, [line.strip()[:100] for line in se.grep_sync(args).content.splitlines()])
        got = se._grep_with_rg(args, root, root, se.ScanBudget())
        if got is None:
            print("native fallback", se.grep_sync(args).truncated)
        else:
            print("rg", got.content[:240], got.truncated)


def probe_legacy(d):
    p = s.sessions_dir(d)
    p.mkdir(parents=True, exist_ok=True)
    (p / "legacy.json").write_text(
        json.dumps(
            {
                "id": "legacy",
                "title": "legacy",
                "messages": [{"role": "user", "content": "new"}],
                "usage": [100, 10, 20, 0],
            }
        )
    )
    print("legacy usage", s._load_legacy(p / "legacy.json", "legacy")[1].usage, s.load_session(d, "legacy")[1].usage)


def probe_quota(d):
    from codepulse import provider_quota as pq
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from unittest.mock import patch
    from types import SimpleNamespace
    from codepulse.usage_stats import UsageEvent, provider_usage_rows

    cfg = SimpleNamespace(name="demo", model="local")
    events = [UsageEvent(1, "2026-01-01", 1, d, "demo", "s", "local", "demo", 5, 3, 0, 0)]
    print(
        "usage list vs iterator",
        provider_usage_rows([cfg], events)[0].requests,
        provider_usage_rows([cfg], iter(events))[0].requests,
    )
    started, release = Event(), Event()

    def delayed(projects, **kwargs):
        started.set()
        release.wait(timeout=3)
        return SimpleNamespace(events=(), scanned_at=time.time())

    with patch.object(pq, "collect_usage_dataset", side_effect=delayed) as scan:
        with ThreadPoolExecutor(4) as pool:
            jobs = [pool.submit(pq._get_usage_dataset, [(Path(d), "demo")]) for _ in range(4)]
            assert started.wait(3)
            release.set()
            assert all(job.result() is not None for job in jobs)
        print("concurrent quota scans", scan.call_count)


def probe_retention(d):
    from codepulse import background as bg
    from types import SimpleNamespace
    from unittest.mock import patch

    hub = bg.BackgroundTasks()
    scope = ("test", "s")
    with patch.object(bg.background_registry, "forget"):
        for i in range(25):
            task = bg._Task(str(i), "", "", "", scope)
            task.process = SimpleNamespace(pid=0, wait=lambda: 0)
            task.drained.set()
            hub._tasks[str(i)] = task
            hub._order.append(str(i))
            hub._prune(scope)
        for task in list(hub._tasks.values()):
            hub._await(task)
    print("finished kept", len(hub.snapshot(scope)), "limit", bg._MAX_FINISHED)


def probe_archive(d):
    from unittest.mock import patch

    c = SessionController(d)
    c.conversation.add_user("question")
    c.conversation.add_assistant("A" * 300000)
    c.save()
    p = c.writer.path
    start = p.stat().st_size
    for i in range(5):
        c.conversation.patch_message(-1, turn_status="failed" if i % 2 == 0 else "answered")
    c.close()
    print("bytes before/after 5 patches", start, p.stat().st_size)
    from codepulse import sessions_codec as codec

    replay = codec._ArchiveReplay()
    with patch.object(codec.json, "loads", wraps=json.loads) as parse:
        replay.feed_file(p)
        print("archive bytes", p.stat().st_size, "decoded bytes", sum(len(c.args[0]) for c in parse.call_args_list))


def probe_md(d):
    from codepulse.stream_markdown import stream_tail
    from statistics import median

    for size in [500, 1000, 2000, 4000]:
        src = "~~~python\n" + "result = calculate(x)\n" * size
        totals = []
        for _ in range(3):
            t = time.perf_counter()
            previous, code = "", None
            for i in range(10, len(src) + 1, 256):
                prefix = src[:i]
                cut, code = stream_tail(prefix, previous, code)
                previous = prefix[cut:]
            totals.append(time.perf_counter() - t)
        print("fence", size, round(median(totals) * 1000, 2), "ms")


def probe_output(d):
    from codepulse import background as bg
    import tracemalloc

    hub = bg.BackgroundTasks()
    task = bg._Task("T", "", "", "", ("", ""))
    task.output += b"x" * bg.OUTPUT_LIMIT
    hub._tasks["T"] = task
    tracemalloc.start()
    print(
        "output_text at EOF and traced bytes", hub.output_text("T", len(task.output)), tracemalloc.get_traced_memory()
    )
    tracemalloc.stop()


def probe_preview(d):
    from unittest.mock import patch

    from codepulse import sessions_codec as codec

    path = s.get_session_file_path(d, "many")
    path.parent.mkdir(parents=True, exist_ok=True)
    question = json.dumps(dict(role="user", content="q"))
    answer = json.dumps(dict(role="assistant", content="sentence. " * 500))
    path.write_bytes((question + "\n" + answer + "\n").encode() * 500)
    with patch.object(codec, "_preview_text", wraps=codec._preview_text) as spy:
        start = time.perf_counter()
        replay = codec._ArchiveReplay(keep_messages=False)
        replay.feed_file(path)
        meta = replay.meta(path, "many")
        print("preview calls/ms", spy.call_count, round((time.perf_counter() - start) * 1000, 1))
        assert meta.message_count == 1000 and spy.call_count == 1


def probe_perf(d):
    from codepulse.filehistory import FileHistory
    from statistics import median

    s.set_client("desktop")
    for idx in range(200):
        path = s.get_session_file_path(d, f"s{idx}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"role": "user", "content": "sample", "ts": time.time()}) + "\n", encoding="utf8")
    for i in range(4):
        wait = []
        t = time.perf_counter()
        metas = s.list_sessions(d, fast_uncached_bytes=65536, deferred=wait)
        print("list 200", len(metas), "deferred", len(wait), "ms", round((time.perf_counter() - t) * 1000, 2))
        if i == 0:
            t = time.perf_counter()
            for archive, sid, fp in wait:
                s.warm_jsonl_meta(d, archive, sid, fp)
            print("warm deferred ms", round((time.perf_counter() - t) * 1000, 2))
        else:
            assert not wait and all(meta.title == "sample" for meta in metas)
    f = FileHistory(d, "perf")
    calls = 0
    old = f.store._read

    def counted(key):
        nonlocal calls
        calls += 1
        return old(key)

    f.store._read = counted
    hist = []
    timings = []
    for i in range(1, 107):
        hist.extend([Message(role="user", content=str(i)), Message(role="assistant", content="answer")])
        t = time.perf_counter()
        calls = 0
        f.make_snapshot(hist, str(i))
        duration = time.perf_counter() - t
        timings.append(duration)
        if i >= 99:
            print("checkpoint", i, calls, round(duration * 1000, 2))
    print("med before vs after", round(median(timings[94:100]) * 1000, 2), round(median(timings[100:]) * 1000, 2))


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    probes = [
        probe_files,
        probe_resume,
        probe_usage,
        probe_stream,
        probe_automation,
        probe_search,
        probe_legacy,
        probe_quota,
        probe_retention,
        probe_archive,
        probe_md,
        probe_output,
        probe_preview,
        probe_perf,
    ]
    for probe in probes:
        if sys.argv[1:] and probe.__name__[6:] not in sys.argv[1:]:
            continue
        print("\n---", probe.__name__, "---", flush=True)
        with tempfile.TemporaryDirectory(prefix="cp-review-") as d:
            os.environ.update(
                CODEPULSE_CACHE_DIR=d + "/cache", CODEPULSE_HOME=d + "/home", CODEPULSE_AUTOMATION_HOME=d + "/sched"
            )
            s.set_client("terminal")
            probe(d)
