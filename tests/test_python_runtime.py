import asyncio
import json
import os
from pathlib import Path
import sys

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
    result = asyncio.run(registry.execute('run', {'command': 'python -c "import sys; print(sys.executable)"'}))
    assert not result.is_error
    observed = Path(json.loads(result.content)['stdout'].strip()).absolute()
    assert observed == command_python(tmp_path) == Path(sys.executable).absolute()


def test_project_python_symlink_is_not_resolved_out_of_venv(tmp_path):
    import pytest
    executable = tmp_path / '.venv/bin/python'
    executable.parent.mkdir(parents=True)
    try:
        executable.symlink_to(sys.executable)
    except OSError:
        pytest.skip('Creating symlinks is unavailable on this system')
    assert command_python(tmp_path) == executable.absolute()
