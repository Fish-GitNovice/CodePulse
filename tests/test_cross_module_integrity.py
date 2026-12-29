"""独立行为验收。所有写入仅指向临时夹具，断言按用户预期编写。"""

import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS

import pytest


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    for k, sub in [
        ("CODEPULSE_HOME", "home"),
        ("CODEPULSE_CACHE_DIR", "cache"),
        ("CODEPULSE_RENDER_CACHE", "render"),
        ("CODEPULSE_AUTOMATION_HOME", "automation"),
    ]:
        monkeypatch.setenv(k, str(tmp_path / sub))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "git-test"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.email", "demo@example.com")
    git(root, "config", "user.name", "LocalTest")
    (root / "main.txt").write_text("baseline")
    (root / ".gitignore").write_text("*.local.db\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root


@pytest.mark.parametrize("case", ["switched", "ignored", "normal", "unchanged"])
def test_worktree_cleanup_checks_ignored_data_and_original_branch(repo, case):
    from codepulse.worktree.manager import Manager

    async def run():
        m = Manager(repo, symlink_dirs=[])
        wt = await m.create("agent-a1234567")
        p = Path(wt.path)
        assert p.resolve().is_relative_to(repo.resolve())
        if case == "switched":
            (p / "delivery.txt").write_text("new work")
            git(p, "add", "delivery.txt")
            git(p, "commit", "-qm", "feature")
            sha = git(p, "rev-parse", "HEAD")
            git(p, "switch", "-qc", "investigation", "HEAD~1")
        if case in ("normal", "ignored"):
            output = p / ("notes.local.db" if case == "ignored" else "notes.db")
            output.write_text("user data to keep")
        report = await m.auto_cleanup(wt.name)
        if case == "switched":
            assert wt.branch in git(repo, "branch", "--contains", sha, "--format=%(refname:short)").splitlines()
        elif case == "unchanged":
            assert not report.kept
        else:
            assert output.is_file()

    asyncio.run(run())


def test_legacy_team_config_roundtrip(tmp_path):
    from codepulse.team.manager import TeamManager

    original = TeamManager(tmp_path).create("legacy", backend="in-process")
    cfg = original.directory / "config.json"
    data = json.loads(cfg.read_text(encoding="utf-8"))
    del data["generation"]
    cfg.write_text(json.dumps(data), encoding="utf-8")
    old = TeamManager(tmp_path).require("legacy")
    old.save()
    old.mailbox("lead").send("lead", "hello")
    assert TeamManager(tmp_path).require("legacy").mailbox("lead").receive()[0].text == "hello"


def test_team_removed(tmp_path):
    from codepulse.team.manager import TeamManager

    one = TeamManager(tmp_path)
    name = one.create("demo", backend="in-process").name
    two = TeamManager(tmp_path)
    assert two.get(name)
    asyncio.run(one.delete(name))
    assert not one.get(name)
    assert not two.list()
    with pytest.raises(ValueError):
        two.update_tasks(name, lambda rows: rows.append(dict(id="t", title="new", status="pending", blocked_by=[])))
    assert not (one.root / name).exists()


def test_team_replacement_rejects_stale_objects(tmp_path):
    from codepulse.team.manager import TeamManager

    one = TeamManager(tmp_path)
    team = one.create("project", backend="in-process")
    two = TeamManager(tmp_path)
    old = two.require(team.name)
    mailbox = old.mailbox("lead")
    asyncio.run(one.delete(team.name))
    with pytest.raises(ValueError):
        mailbox.send("lead", "late")
    with pytest.raises(ValueError):
        old.save_progress(old.resolve("lead"))
    assert not old.directory.exists()
    replacement = one.create("project", backend="in-process")
    # Even identical wall-clock timestamps cannot authorize an old object.
    cfg = replacement.directory / "config.json"
    data = json.loads(cfg.read_text(encoding="utf-8"))
    data["created_at"] = replacement.created_at = old.created_at
    cfg.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        mailbox.receive()
    with pytest.raises(ValueError):
        old.save_progress(old.resolve("lead"))
    assert not (replacement.directory / "progress").exists()
    assert not (replacement.directory / "mailboxes").exists()
    with pytest.raises(ValueError):
        old.save()
    with pytest.raises(ValueError):
        two.update_tasks("project", lambda rows: rows.clear())
    assert one.tasks("project") == []


@pytest.mark.parametrize("case", ["context", "empty", "delete", "anchor", "missing", "section", "mixed", "normal"])
def test_patch_preserves_non_target_lines(tmp_path, case):
    from codepulse.tool import new_default_registry

    before, body, expected = {
        "context": ("注意  \nold\n".encode(), "@@\n 注意\n-old\n+new", "注意  \nnew\n".encode()),
        "empty": (b"", "@@\n+first", b"first\n"),
        "delete": (b"only\n", "@@\n-only", b""),
        "anchor": (
            b"[dev]\nname=A\n[prod]\nname=B\n",
            "@@ [prod]\n-name=A\n+name=C",
            b"[dev]\nname=A\n[prod]\nname=B\n",
        ),
        "missing": (b"key=A\n", "@@ missing\n-key=A\n+key=C", b"key=A\n"),
        "section": (b"[prod]\nkey=B\n[dev]\nkey=A\n", "@@ [prod]\n-key=A\n+key=C", b"[prod]\nkey=B\n[dev]\nkey=A\n"),
        "mixed": (b"a\r\nold\nb  \r\n", "@@\n a\n-old\n+new\n b", b"a\r\nnew\nb  \r\n"),
        "normal": (b"name=A\r\n", "@@\n-name=A\n+name=C", b"name=C\r\n"),
    }[case]
    p = tmp_path / "options.txt"
    p.write_bytes(before)
    patch = f"*** Begin Patch\n*** Update File: {p.name}\n{body}\n*** End Patch"
    res = asyncio.run(new_default_registry(tmp_path).execute("apply_patch", dict(patch=patch)))
    if case in ("anchor", "missing", "section"):
        assert res.is_error and p.read_bytes() == before
        return
    assert not res.is_error and p.read_bytes() == expected


def test_guard_distinguishes_copy_sources_from_overwrite_targets(tmp_path):
    import hashlib

    from codepulse.artifacts import protect_command_inputs

    p = tmp_path / "report.html"
    p.write_bytes(b"original")
    guarded = {p: (0, 8, hashlib.sha256(p.read_bytes()).hexdigest(), p.read_bytes())}
    for cmd in (
        "Copy-Item report.html other.html",
        "cat report.html > other.html",
        "python -c \"from pathlib import Path; Path('out').write_bytes(Path('report.html').read_bytes())\"",
    ):
        assert protect_command_inputs(tmp_path, "copy", cmd, guarded)[p].read_bytes() == b"original"
    for cmd in (
        "Copy-Item other.html report.html",
        "cat report.html > report.html",
        "python -c \"from pathlib import Path; Path('report.html').write_text(Path('report.html').read_text())\"",
    ):
        with pytest.raises(PermissionError):
            protect_command_inputs(tmp_path, "copy", cmd, guarded)


def test_parallel_writer(tmp_path):
    import codepulse.tool.bash as shell
    from codepulse.agent.context import active_agent
    from codepulse.artifacts import record_workspace_deliverable
    from codepulse.conversation import Conversation

    p = tmp_path / "report.html"
    p.write_text("original")
    record_workspace_deliverable(tmp_path, p, "peerA")
    c = Conversation()
    c.add_user("运行一下本地测试")
    owner = NS(context_manager=NS(runtime=NS(session_id="runnerB")))

    async def run():
        # A marker coordinates the writer. Only the editor writes to report.html.
        command = "python -c \"import time; print(19); open('started','w').close(); time.sleep(1.8)\""
        with active_agent(owner, c):
            pending = asyncio.create_task(shell.Bash(tmp_path).execute(dict(command=command)))
            for _ in range(500):
                if (tmp_path / "started").exists() or pending.done():
                    break
                await asyncio.sleep(0.01)
            if pending.done():
                pytest.fail(pending.result().content)
            assert (tmp_path / "started").exists()
            import sys

            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; Path('report.html').write_text('NEW saved in the editor')",
                ],
                cwd=tmp_path,
                check=True,
            )
            assert p.read_text() == "NEW saved in the editor" and not pending.done()
            return await pending

    res = asyncio.run(run())
    assert res.is_error and res.code == "deliverable_conflict"
    payload = json.loads(res.content)
    assert "19" in payload["stdout"]
    backup = Path(payload["original_backups"][str(p.resolve())])
    assert backup.is_relative_to(tmp_path) and backup.read_bytes() == b"original"
    assert p.read_text() == "NEW saved in the editor"


@pytest.mark.parametrize("case", ["current", "normal"])
def test_export_includes_unsaved_turns(tmp_path, monkeypatch, case):
    from codepulse import sessions
    from codepulse.conversation import Conversation
    from codepulse.desktop.shell import desktop_session_actions as actions

    root = tmp_path / "demo"
    root.mkdir()
    c = Conversation()
    c.add_user("one")
    c.add_assistant("reply")
    sessions.save_session(str(root), "test1", c, model="m")
    notices = []
    win = NS(
        project=root,
        session_id="test1",
        chat_title=NS(toolTip=lambda: "one"),
        conversation=c,
        _set_status=lambda msg, **kw: notices.append(msg),
    )
    target = tmp_path / "export"
    if case == "current":
        c.add_user("MY NEW QUESTION")
        c.add_assistant("MY NEW ANSWER")

    def choose(*a):
        return str(target), "Markdown (*.md)"

    monkeypatch.setattr(actions.QFileDialog, "getSaveFileName", choose)
    actions.export_current_session(win, "markdown")
    file = tmp_path / "export.md"
    data = file.read_text(encoding="utf-8") if file.exists() else ""
    if case == "current":
        assert "MY NEW ANSWER" in data
    else:
        assert "reply" in data


def test_tui_delete(tmp_path):
    import sys

    from codepulse import sessions
    from codepulse.conversation import Conversation
    from codepulse.session.lease import inspect_session_lease
    from codepulse.tui.history import SessionScreen

    c = Conversation()
    c.add_user("existing work")
    sid = "running"
    sessions.save_session(str(tmp_path), sid, c, model="demo")
    meta = sessions.load_session(str(tmp_path), sid)[0]
    picker = NS(
        _metas=[meta],
        _filtered=[meta],
        _project_dir=str(tmp_path),
        _meta_for_row=lambda: meta,
        _refresh_table=lambda: None,
        app=NS(context_runtime=NS(session_id="other")),
        query_one=lambda *a: NS(update=print),
    )
    owned = """from codepulse.session.lease import SessionLease
import sys,os
lease=SessionLease.acquire(sys.argv[1],sys.argv[2],client='web',run_id='run')
try:
    print(os.getpid(),flush=True)
    sys.stdin.readline()
finally:
    lease.release()
"""
    child = subprocess.Popen(
        [sys.executable, "-c", owned, str(tmp_path), sid], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        worker_pid = int(child.stdout.readline().strip())
        assert worker_pid != os.getpid() and inspect_session_lease(tmp_path, sid).pid == worker_pid
        SessionScreen._delete_if_confirmed(picker, True)
        assert sessions.get_session_file_path(str(tmp_path), sid).exists() and inspect_session_lease(tmp_path, sid)

    finally:
        child.communicate("done\n", timeout=15)


@pytest.mark.parametrize("case", ["staged_initial", "new_commit", "changed"])
def test_next_git(tmp_path, repo, case):
    from starlette.testclient import TestClient

    from codepulse.server.app import ServerState, create_app

    if case == "staged_initial":
        repo = tmp_path / "initial"
        repo.mkdir()
        git(repo, "init", "-q")
    if case == "changed":
        p = repo / "main.txt"
    else:
        p = repo / "test.txt"
    p.write_bytes(b"abc789\n")
    if case in ("staged_initial", "new_commit"):
        git(repo, "add", p.name)
    state = ServerState(
        token="unit-test-only",
        extra_projects=[repo],
        allowed_hosts={"testserver"},
        user_config_file=tmp_path / "config.yaml",
    )
    state.projects = lambda scope=None: [repo]
    with TestClient(create_app(state)) as client:

        def call(endpoint, **kw):
            res = client.get(
                "/api/git/" + endpoint,
                params={"project": str(repo), **kw},
                headers={"Authorization": "Bearer unit-test-only"},
            )
            assert res.status_code == 200, res.text
            return res.json()

        files = call("status")["files"]
        diff = call("diff", path=p.name)
        assert files and "abc789" in diff["diff"] and not diff["error"]
        assert "abc789" in call("diff")["diff"]


@pytest.mark.parametrize("case", ["impossible", "seconds", "ordinary"])
def test_schedule(tmp_path, monkeypatch, case):
    from codepulse.automation.server import AutomationService
    from codepulse.desktop.automation.desktop_automation_ui import format_recurrence

    monkeypatch.setenv("CODEPULSE_DISABLE_NOTIFICATIONS", "1")
    s = AutomationService(tmp_path / "automation")
    s.start()
    try:
        args = dict(action="create", name="reminder", kind="reminder", prompt="test", timezone="Asia/Shanghai")
        if case == "impossible":
            args.update(trigger="cron", cron="0 9 31 2 *")
        else:
            args.update(trigger="interval", seconds=90 if case == "seconds" else 120)
        try:
            data = s.dispatch("schedule", str(tmp_path), args)
        except ValueError:
            if case == "impossible":
                return
            raise
        task = data["task"]
        label = format_recurrence(task["spec"])
        assert task["state"] != "active" or data["next_run_time"]
        if case == "seconds":
            assert label == "每 1 分 30 秒"
        if case == "ordinary":
            assert label == "每 2 分钟"
    finally:
        s.close()


@pytest.mark.parametrize("failure", ["none", "publish", "both"])
def test_skill_overwrite_preserves_old_files_on_double_failure(tmp_path, monkeypatch, failure):
    import io
    import zipfile

    from codepulse.skills.install import _extract

    target = tmp_path / "my-demo"
    target.mkdir()
    old = target / "notes.txt"
    old.write_bytes(b"original docs")
    (target / "SKILL.md").write_text("---\nname: my-demo\ndescription: original\n---\noriginal", encoding="utf-8")
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w") as data:
        data.writestr("my-demo/SKILL.md", "---\nname: my-demo\ndescription: test skill\n---\nnew version\n")
    real = Path.replace

    def replace(p, dest):
        if dest == target and failure != "none" and (failure == "both" or p.name == target.name):
            raise PermissionError("temporary destination unavailable")
        return real(p, dest)

    monkeypatch.setattr(Path, "replace", replace)
    with zipfile.ZipFile(z) as data:
        if failure == "none":
            _extract(data, target, overwrite=True)
            assert "new version" in (target / "SKILL.md").read_text()
        else:
            with pytest.raises(PermissionError) as caught:
                _extract(data, target, overwrite=True)
            if failure == "both":
                assert "原版已保留" in str(caught.value)
            copies = list(tmp_path.rglob("notes.txt"))
            assert any(f.read_bytes() == b"original docs" for f in copies)


@pytest.mark.parametrize("case", ["model_first", "name_first"])
def test_provider_choice(tmp_path, monkeypatch, case):
    import yaml

    from codepulse import config, llm
    from codepulse.headless import _select_provider
    from codepulse.session.runtime_pool import SessionBuildSpec, build_session_service

    rows = [
        dict(name="primary", model="research", api_key="local", protocol="openai"),
        dict(name="research", model="research-v2", api_key="local", protocol="openai"),
    ]
    if case == "name_first":
        rows.reverse()
    f = config.user_config_path()
    assert f.is_relative_to(tmp_path)
    f.parent.mkdir(exist_ok=True)
    f.write_text(yaml.safe_dump(dict(providers=rows)), encoding="utf-8")
    providers = config.load_effective(tmp_path).providers
    pick = _select_provider(providers, "research")

    class SelectionCaptured(Exception):
        pass

    built = []

    def capture(cfg):
        built.append(cfg.name)
        raise SelectionCaptured()

    monkeypatch.setattr(llm, "new_provider", capture)
    with pytest.raises(SelectionCaptured):
        build_session_service(SessionBuildSpec(cwd=tmp_path, model="research"))
    assert built == ["research"] and pick.name == "research"


@pytest.mark.parametrize("case", ["formfeed", "unicode_separator", "normal"])
def test_search_read(tmp_path, case):
    from codepulse.tool import new_default_registry
    from codepulse.tool.search_worker import search_pool

    sep = {"formfeed": "\f", "unicode_separator": "\u2028", "normal": " "}[case]
    name = "source.py"
    (tmp_path / name).write_bytes(("# heading" + sep + "part two\nSENTINEL = 42\nelsewhere = 0\n").encode())
    reg = new_default_registry(tmp_path)

    async def run():
        search = await reg.execute("search", dict(path=name, pattern="SENTINEL"))
        assert not search.is_error and "SENTINEL" in search.content, search.content
        import re

        line = int(re.search("source.py:(\\d+):", search.content).group(1))
        read = await reg.execute("read", dict(path=name, offset=line, limit=1))
        assert not read.is_error and "SENTINEL" in read.content

    try:
        asyncio.run(run())
    finally:
        search_pool().close()


@pytest.mark.skipif(os.name != "nt", reason="Windows handle sharing semantics")
@pytest.mark.parametrize("case", ["archive", "tool_log"])
def test_partial_delete(tmp_path, case):
    from codepulse import sessions
    from codepulse.conversation import Conversation

    sid = "saved"
    c = Conversation()
    c.add_user("retained message")
    sessions.save_session(str(tmp_path), sid, c, model="model")
    path = sessions.get_session_file_path(str(tmp_path), sid)
    from codepulse.filehistory import FileHistory

    h = FileHistory(tmp_path, sid)
    demo = tmp_path / "doc.txt"
    demo.write_bytes(b"first")
    h.make_snapshot([], "initial")
    h.track_edit("doc.txt")
    demo.write_bytes(b"second")
    assert len(FileHistory(tmp_path, sid).snapshots) == 1
    before = path.read_bytes()
    extra = path.parent / "tool-results" / "test.log"
    extra.parent.mkdir(exist_ok=True)
    extra.write_bytes(b"in use")
    with (path if case == "archive" else extra).open("rb"), pytest.raises(OSError):
        sessions.delete_session(str(tmp_path), sid)
    remaining = len(FileHistory(tmp_path, sid).snapshots)
    assert path.exists() and path.read_bytes() == before and extra.exists() and remaining == 1
    assert sessions.delete_session(str(tmp_path), sid)
    assert not path.parent.exists()


def test_provider_alias_requires_unique_match():
    from codepulse.config import select_provider

    providers = [NS(name="first", model="m"), NS(name="second", model="m")]
    with pytest.raises(ValueError, match="唯一"):
        select_provider(providers, "m")
    assert select_provider(providers, "SECOND") is providers[1]
