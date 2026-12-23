"""Choose the same Python for shell commands and the model's environment facts."""
from pathlib import Path
import os
import sys
import shutil


def command_python(cwd: str | Path) -> Path | None:
    for relative in ('.venv/Scripts/python.exe', '.venv/bin/python', 'venv/Scripts/python.exe', 'venv/bin/python'):
        candidate = Path(cwd) / relative
        if candidate.is_file():
            # POSIX virtualenv executables are usually symlinks. Resolving one
            # to the base interpreter would silently leave the virtualenv.
            return candidate.absolute()
    runtime = Path(sys.executable)
    if getattr(sys, 'frozen', False):
        for name in ('python', 'python3'):
            found = shutil.which(name)
            if found and Path(found) != runtime and 'windowsapps' not in Path(found).parent.name.lower():
                return Path(found).absolute()
        return None
    if runtime.name.lower() == 'pythonw.exe' and runtime.with_name('python.exe').is_file():
        runtime = runtime.with_name('python.exe')
    return runtime.absolute()


def command_environment(cwd: str | Path, env: dict[str, str]) -> dict[str, str]:
    executable = command_python(cwd)
    if executable is None:
        return dict(env)
    path_key = next((k for k in env if k.upper() == 'PATH'), 'PATH')
    result = dict(env)
    result[path_key] = str(executable.parent) + os.pathsep + result.get(path_key, '')
    # Do not leak a different inherited virtualenv label into the child.
    for key in list(result):
        if key.upper() == 'VIRTUAL_ENV':
            result.pop(key)
    if (executable.parent.parent / 'pyvenv.cfg').is_file():
        result['VIRTUAL_ENV'] = str(executable.parent.parent)
    return result
