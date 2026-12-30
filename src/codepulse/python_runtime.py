"""Choose the same Python for shell commands and the model's environment facts."""
from pathlib import Path
import os
import sys
import shutil


def _is_unrelated_app_venv(runtime: Path, cwd: str | Path) -> bool:
    """True when runtime lives inside a virtualenv whose project does not contain cwd."""
    venv_dir = runtime.parent.parent
    if not (venv_dir / 'pyvenv.cfg').is_file():
        return False
    try:
        project_root = venv_dir.parent.resolve(strict=False)
        target = Path(cwd).resolve(strict=False)
        target.relative_to(project_root)
        return False
    except (OSError, ValueError):
        return True


def _find_system_python(runtime: Path) -> Path | None:
    excluded_dir = os.path.normcase(str(runtime.parent.resolve(strict=False)))
    search_dirs: list[str] = []
    for entry in os.environ.get('PATH', '').split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        try:
            entry_resolved = os.path.normcase(str(Path(entry).resolve(strict=False)))
        except OSError:
            continue
        if entry_resolved == excluded_dir:
            continue
        search_dirs.append(entry)
    if sys.platform.startswith('linux'):
        from .permission.os_sandbox import LINUX_RUNTIME_DIRS, sandbox_enabled

        if sandbox_enabled():
            # A host-only PATH alias (e.g. ~/.local/bin/python) must not
            # outrank a python3 that the command can actually execute.
            visible = [p for p in search_dirs if any(Path(p).is_relative_to(root) for root in LINUX_RUNTIME_DIRS)]
            if visible != search_dirs:
                selected = _python_on_path(runtime, os.pathsep.join(visible))
                if selected is not None:
                    return selected
    return _python_on_path(runtime, os.pathsep.join(search_dirs))


def _python_on_path(runtime: Path, search_path: str) -> Path | None:
    if not search_path:
        return None
    runtime_resolved = os.path.normcase(str(runtime.resolve(strict=False)))
    for name in ('python', 'python3'):
        found = shutil.which(name, path=search_path)
        if not found:
            continue
        candidate = Path(found)
        if 'windowsapps' in str(candidate.parent).lower():
            continue
        try:
            # A POSIX venv normally links to the system binary. Invoking the
            # latter directly does not activate the unrelated application's venv.
            if (os.path.normcase(str(candidate.resolve(strict=False))) == runtime_resolved
                    and not (os.name == 'posix' and runtime.is_symlink())):
                continue
        except OSError:
            continue
        return candidate.absolute()
    return None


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
    if _is_unrelated_app_venv(runtime, cwd):
        system_python = _find_system_python(runtime)
        if system_python is not None:
            return system_python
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
