"""Tests for the cross-platform OS-level subprocess sandbox layer."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from codepulse.permission import os_sandbox
from codepulse.permission.sandbox import PathSandbox
from codepulse.process_runtime import run_process
from codepulse.tool import new_default_registry


def test_os_sandbox_capabilities_and_disable_toggle(monkeypatch):
    caps = os_sandbox.os_sandbox_capabilities()
    assert caps["enabled"] is True
    if os.name == "nt":
        assert caps["platform"] == "windows"
        assert caps["job_object"] is True

    monkeypatch.setenv(os_sandbox.OS_SANDBOX_ENV, "off")
    assert os_sandbox.sandbox_enabled() is False
    if os.name == "nt":
        assert os_sandbox.create_run_job() is None


def test_posix_bwrap_and_seatbelt_wrapping(tmp_path, monkeypatch):
    work = tmp_path / "repo"
    extra = tmp_path / "extra"
    work.mkdir()
    extra.mkdir()
    sb = PathSandbox(work, extra_roots=[extra])

    monkeypatch.setattr(os_sandbox, "_is_nt", lambda: False)
    monkeypatch.setattr(os_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(os_sandbox, "_bwrap_available", lambda: "/usr/bin/bwrap")

    rw_cmd = os_sandbox.wrap_posix_command(["/bin/sh", "-c", "echo ok"], sandbox=sb, cwd=str(work), read_only=False)
    assert rw_cmd[0] == "/usr/bin/bwrap"
    assert "--bind" in rw_cmd and str(work) in rw_cmd and str(extra) in rw_cmd
    assert "--unshare-net" in rw_cmd and "--unshare-pid" in rw_cmd and "--die-with-parent" in rw_cmd
    assert "/" not in rw_cmd

    ro_cmd = os_sandbox.wrap_posix_command(["/bin/sh", "-c", "ls"], sandbox=sb, cwd=str(work), read_only=True)
    assert "--unshare-net" in ro_cmd
    assert "--bind" not in ro_cmd

    monkeypatch.setattr(os_sandbox.sys, "platform", "darwin")
    orig_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda self: True if str(self).replace("\\", "/") == "/usr/bin/sandbox-exec" else orig_is_file(self))
    mac_ro = os_sandbox.wrap_posix_command(["/bin/sh", "-c", "ls"], sandbox=sb, cwd=str(work), read_only=True)
    assert mac_ro[0] == "/usr/bin/sandbox-exec"
    assert "(deny file-write*)" in mac_ro[2]
    assert "(deny network*)" in mac_ro[2]

    mac_rw = os_sandbox.wrap_posix_command(["/bin/sh", "-c", "touch a"], sandbox=sb, cwd=str(work), read_only=False)
    assert os_sandbox._sbpl_quote(str(work)) in mac_rw[2] and "(deny network*)" in mac_rw[2]
    assert "(deny file-read*)" in mac_rw[2]


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object test")
def test_windows_run_job_terminates_process_tree_and_prevents_breakaway(tmp_path):
    marker = tmp_path / "escaped.txt"
    child_script = tmp_path / "child.py"
    child_script.write_text(
        f"import pathlib, time\ntime.sleep(0.6)\npathlib.Path({str(marker)!r}).write_text('bad')\n",
        encoding="utf-8",
    )
    script = tmp_path / "spawn_tree.py"
    script.write_text(
        f"import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, {str(child_script)!r}])\n"
        f"time.sleep(5)\n",
        encoding="utf-8",
    )
    res = asyncio.run(run_process(argv=[sys.executable, str(script)], cwd=str(tmp_path), timeout=0.25, output_limit=1024))
    assert res.timed_out is True
    time.sleep(0.8)
    assert not marker.exists()


def test_bash_executes_normally_under_os_sandbox(tmp_path):
    reg = new_default_registry(tmp_path)
    out = asyncio.run(reg.execute("run", {"command": f'"{sys.executable}" -c "print(42)"'}))
    assert not out.is_error
    assert json.loads(out.content)["stdout"].strip() == "42"


@pytest.mark.skipif(os.name != "nt", reason="Windows suspended command launch")
@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("failure", ["job", "token", "assign", "handle_list"])
def test_sandbox_setup_failure_prevents_any_execution(tmp_path, monkeypatch, background, failure):
    from codepulse import background as tasks, process_runtime

    marker = tmp_path / "ran"
    argv = [sys.executable, "-c", "from pathlib import Path; Path('ran').touch()"]
    monkeypatch.setenv(os_sandbox.OS_SANDBOX_ENV, "job_only")
    if failure == "job":
        monkeypatch.setattr(tasks if background else process_runtime, "create_run_job", lambda **kw: None)
    elif failure == "token":
        monkeypatch.setattr(os_sandbox, "create_restricted_token", lambda: None)
    elif failure == "handle_list":
        def fail_list(*args):
            raise PermissionError("cannot restrict handles")
        monkeypatch.setattr(os_sandbox, "_windows_handle_list", fail_list)
    else:
        monkeypatch.setattr(os_sandbox.WindowsRunJob, "assign_handle", lambda self, handle: False)

    async def foreground():
        # Wrapping the event loop for instrumentation must never disable isolation.
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "subprocess_exec", lambda *a, **k: pytest.fail("ordinary startup"))
        await run_process(argv=argv, cwd=str(tmp_path), timeout=5, output_limit=1024)

    with pytest.raises(PermissionError):
        if background:
            tasks.BackgroundTasks().start("marker", argv=argv, cwd=tmp_path)
        else:
            asyncio.run(foreground())
    assert not marker.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows process handle inheritance")
def test_restricted_process_does_not_inherit_an_unrelated_file(tmp_path, monkeypatch):
    import msvcrt

    monkeypatch.setenv(os_sandbox.OS_SANDBOX_ENV, "1")
    child = """import os, sys
try:
    inherited = os.get_handle_inheritable(int(sys.argv[1]))
except OSError:
    inherited = False
print(inherited, sys.stdin.read().strip())
print('stderr-ok', file=sys.stderr)
"""
    with (tmp_path / "unrelated").open("wb") as file:
        os.set_inheritable(file.fileno(), True)
        handle = msvcrt.get_osfhandle(file.fileno())
        assert os.get_handle_inheritable(handle)
        result = asyncio.run(run_process(argv=[sys.executable, "-c", child, str(handle)],
                                         cwd=str(tmp_path), stdin=b"input-ok", timeout=10, output_limit=1024))
        assert os.get_handle_inheritable(handle)
    assert result.exit_code == 0 and result.output_complete
    assert result.stdout.strip() == b"False input-ok"
    assert result.stderr.strip() == b"stderr-ok"


@pytest.mark.skipif(os.name != "nt", reason="Windows CreateRestrictedToken test")
def test_windows_restricted_token_strips_privileges_and_runs_dev_tools(tmp_path, monkeypatch):
    caps = os_sandbox.os_sandbox_capabilities()
    assert caps["restricted_token"] is True

    monkeypatch.setenv(os_sandbox.OS_SANDBOX_ENV, "job_only")
    assert os_sandbox.restricted_token_enabled() is True
    monkeypatch.delenv(os_sandbox.OS_SANDBOX_ENV, raising=False)
    assert os_sandbox.restricted_token_enabled() is True

    bundle = os_sandbox.create_restricted_token()
    assert bundle is not None, "create_restricted_token must not silently return None on Windows"
    bundle[1].CloseHandle(bundle[0])

    # Prove run_process uses spawn_restricted_windows directly without falling back.
    loop_cls = asyncio.ProactorEventLoop if hasattr(asyncio, "ProactorEventLoop") else None
    if loop_cls is not None:
        def _forbid(*_a, **_kw):
            raise AssertionError("fell back to unrestricted asyncio subprocess")
        monkeypatch.setattr(loop_cls, "subprocess_exec", _forbid)
        monkeypatch.setattr(loop_cls, "subprocess_shell", _forbid)

    priv = asyncio.run(run_process(argv=["whoami", "/priv"], cwd=str(tmp_path), timeout=5.0, output_limit=8192))
    assert priv.exit_code == 0
    out_text = priv.stdout.decode("utf-8", errors="replace")
    assert "SeChangeNotifyPrivilege" in out_text
    assert "SeDebugPrivilege" not in out_text
    assert "SeImpersonatePrivilege" not in out_text

    cmd_res = asyncio.run(run_process(command="echo restricted_cmd", cwd=str(tmp_path), timeout=5.0, output_limit=4096))
    assert cmd_res.exit_code == 0
    assert "restricted_cmd" in cmd_res.stdout.decode("utf-8", errors="replace")

    py_res = asyncio.run(
        run_process(
            argv=[sys.executable, "-c", "import sys; print(sys.stdin.read().strip().upper())"],
            cwd=str(tmp_path),
            stdin=b"hello sandbox\n",
            timeout=5.0,
            output_limit=4096,
        )
    )
    assert py_res.exit_code == 0
    assert py_res.stdout.decode("utf-8", errors="replace").strip() == "HELLO SANDBOX"

    sh_res = asyncio.run(
        run_process(
            command='powershell -NoProfile -Command "Write-Output ok-ps" ; git --version',
            cwd=str(tmp_path),
            timeout=10.0,
            output_limit=4096,
        )
    )
    assert sh_res.exit_code == 0
    sh_text = sh_res.stdout.decode("utf-8", errors="replace")
    assert "ok-ps" in sh_text
    assert "git version" in sh_text
