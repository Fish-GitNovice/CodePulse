import asyncio
import json
import os
from pathlib import Path
import sys

import pytest

from codepulse.python_runtime import command_environment, command_python
from codepulse.tool import new_default_registry


def test_project_venv_precedes_runtime_and_preserves_unrelated_environment(tmp_path):
    binary = tmp_path / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    binary.parent.mkdir(parents=True)
    binary.touch()
    (binary.parent.parent / 'pyvenv.cfg').touch()
    inherited = {'Path': 'other-python', 'VIRTUAL_ENV': 'old', 'CUSTOM': 'keep'}
    env = command_environment(tmp_path, inherited)
    assert command_python(tmp_path) == binary.absolute()
    assert env['Path'].split(os.pathsep)[0] == str(binary.parent)
    assert env['VIRTUAL_ENV'] == str(binary.parent.parent) and env['CUSTOM'] == 'keep'
    assert inherited['VIRTUAL_ENV'] == 'old'


def test_run_uses_same_python_as_environment_without_global_activation(tmp_path):
    registry = new_default_registry(tmp_path)
    expected = command_python(tmp_path)
    assert expected is not None
    # Some Linux installations provide only the versioned python3 command.
    binary = 'python' if os.name == 'nt' else expected.name
    result = asyncio.run(registry.execute('run', {'command': f'{binary} -c "import sys; print(sys.executable)"'}))
    assert not result.is_error
    observed = Path(json.loads(result.content)['stdout'].strip()).absolute()
    assert observed == expected


def test_unrelated_cwd_prefers_system_python_over_app_venv(tmp_path, monkeypatch):
    from codepulse import python_runtime as runtime

    app_root = tmp_path / 'app'
    app_py = app_root / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    app_py.parent.mkdir(parents=True)
    app_py.touch()
    (app_py.parent.parent / 'pyvenv.cfg').touch()

    sys_dir = tmp_path / 'sys_python'
    sys_dir.mkdir()
    sys_py = sys_dir / ('python.exe' if os.name == 'nt' else 'python')
    sys_py.touch()

    unrelated = tmp_path / 'chats'
    unrelated.mkdir()
    nested = app_root / 'src'
    nested.mkdir()

    monkeypatch.setattr(runtime.sys, 'executable', str(app_py))
    monkeypatch.setattr(runtime.sys, 'frozen', False, raising=False)
    monkeypatch.setenv('PATH', os.pathsep.join(['.', str(app_py.parent), str(sys_dir)]))
    monkeypatch.setattr(runtime.shutil, 'which', lambda name, path=None: str(sys_py) if path and str(sys_dir) in path else str(app_py))

    assert runtime.command_python(unrelated) == sys_py.absolute()
    assert runtime.command_python(nested) == app_py.absolute()

    monkeypatch.setattr(runtime.shutil, 'which', lambda name, path=None: None)
    assert runtime.command_python(unrelated) == app_py.absolute()


def test_project_python_symlink_is_not_resolved_out_of_venv(tmp_path):
    executable = tmp_path / '.venv/bin/python'
    executable.parent.mkdir(parents=True)
    try:
        executable.symlink_to(sys.executable)
    except OSError:
        pytest.skip('Creating symlinks is unavailable on this system')
    assert command_python(tmp_path) == executable.absolute()


@pytest.mark.skipif(os.name != 'posix', reason='Requires a POSIX symlink-based virtualenv')
def test_unrelated_posix_venv_and_system_interpreter_can_share_a_binary(tmp_path, monkeypatch):
    base = tmp_path / 'system/bin/python3'
    base.parent.mkdir(parents=True)
    base.touch(mode=0o755)
    app = tmp_path / 'app/.venv/bin/python3'
    app.parent.mkdir(parents=True)
    (app.parent.parent / 'pyvenv.cfg').touch()
    app.symlink_to(base)
    monkeypatch.setattr(sys, 'executable', str(app))
    monkeypatch.setenv('PATH', os.pathsep.join([str(app.parent), str(base.parent)]))
    assert command_python(tmp_path / 'other') == base
    assert command_python(tmp_path / 'app/src') == app


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux command sandbox mounts')
def test_sandbox_visible_python3_precedes_host_only_python_alias(tmp_path, monkeypatch):
    from codepulse.permission import os_sandbox

    base = tmp_path / 'usr/bin/python3'
    base.parent.mkdir(parents=True)
    base.touch(mode=0o755)
    app = tmp_path / 'app/.venv/bin/python3'
    alias = tmp_path / 'home/bin/python'
    for entry in (app, alias):
        entry.parent.mkdir(parents=True)
        entry.symlink_to(base)
    (app.parent.parent / 'pyvenv.cfg').touch()
    monkeypatch.setattr(sys, 'executable', str(app))
    monkeypatch.setenv('PATH', os.pathsep.join([str(alias.parent), str(app.parent), str(base.parent)]))
    monkeypatch.setattr(os_sandbox, 'LINUX_RUNTIME_DIRS', (str(tmp_path / 'usr'),))
    monkeypatch.setenv(os_sandbox.OS_SANDBOX_ENV, '1')
    assert command_python(tmp_path / 'other') == base
    monkeypatch.setenv(os_sandbox.OS_SANDBOX_ENV, '0')
    assert command_python(tmp_path / 'other') == alias
