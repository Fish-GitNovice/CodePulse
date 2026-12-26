"""Shell identity and argv shared by command execution and permission checks."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Sequence

SHELL_NAMES = ("cmd", "powershell", "pwsh", "sh", "bash")

# shell_argv 是每条 run 命令的前置：shutil.which 是全 PATH 扫描，按名字缓存
# （2026-11-19 性能审计）。找不到的空串同样缓存——中途装 shell 重启生效，
# 与"进程内 PATH 不变"一致。
_shell_paths: dict[str, str] = {}
_REAL_SHUTIL_WHICH = shutil.which


def native_shell() -> str:
    return "cmd" if os.name == "nt" else "sh"


def validate_run_options(args: dict) -> None:
    """Shared validation at both permission and direct execution boundaries."""
    if '\0' in args.get('command', ''):
        raise ValueError('命令包含空字符')
    if 'shell' in args and args['shell'] not in SHELL_NAMES:
        raise ValueError('shell 必须是 cmd、powershell、pwsh、sh 或 bash')
    if 'env' in args:
        env = args['env']
        if not isinstance(env, dict) or any(
            not isinstance(key, str) or not key or '=' in key or '\0' in key
            or not isinstance(value, str) or '\0' in value for key, value in env.items()
        ):
            raise ValueError('env 必须是环境变量名到字符串值的对象，名称不得为空或包含 =、空字符')
        if os.name == 'nt' and len({key.upper() for key in env}) != len(env):
            raise ValueError('Windows 环境变量名不能仅大小写不同')
    if 'expected_exit_codes' in args:
        codes = args['expected_exit_codes']
        if (not isinstance(codes, list) or not codes or len(codes) > 32
                or any(type(code) is not int or not -2147483648 <= code <= 4294967295 for code in codes)):
            raise ValueError('expected_exit_codes 必须是 1–32 项整数退出码数组')


def command_identity(command: str, shell: str | None = None, *, env: dict | None = None,
                     expected_exit_codes: list | None = None) -> str:
    name = shell or native_shell()
    # Existing exact grants remain valid for the original interpreter only.
    identity = command if name == native_shell() else f"[{name}] {command}"
    if env or (expected_exit_codes is not None and set(expected_exit_codes) != {0}):
        options = json.dumps({'env': env or {}, 'expected_exit_codes': sorted(set(expected_exit_codes or [0]))},
                             sort_keys=True, ensure_ascii=False, separators=(',', ':'))
        # Bind approvals to the execution context without persisting env secrets.
        identity = '[context:' + hashlib.sha256(options.encode('utf-8')).hexdigest() + '] ' + identity
    return identity


def which_without_cwd(command: str, path: str | None = None) -> str | None:
    """Resolve an executable on PATH without implicitly searching the current working directory.

    On Windows, Python's ``shutil.which`` prepends ``os.curdir`` unless
    ``NoDefaultCurrentDirectoryInExePath`` is set, allowing an untrusted repo's
    working directory to hijack bare command names like ``powershell``, ``npx``, or ``uvx``.
    """
    if not command:
        return None
    if shutil.which is not _REAL_SHUTIL_WHICH:
        try:
            return shutil.which(command, path=path)
        except TypeError:
            return shutil.which(command)
    if os.path.dirname(command) or (os.name == "nt" and ":" in command):
        return _REAL_SHUTIL_WHICH(command, path=path)
    search_path = os.environ.get("PATH", "") if path is None else path
    if not search_path:
        return None
    dirs = [entry for entry in search_path.split(os.pathsep) if entry and entry != "."]
    if os.name == "nt":
        pathext = [ext for ext in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if ext]
        _, has_ext = os.path.splitext(command)
        candidates = [command] if has_ext else [command + ext for ext in pathext]
        for directory in dirs:
            for candidate in candidates:
                full = os.path.join(directory, candidate)
                if os.path.isfile(full):
                    return full
        return None
    for directory in dirs:
        full = os.path.join(directory, command)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            return full
    return None


_CROSS_PLATFORM_VENV_PYTHONS = frozenset({
    ".venv/Scripts/python.exe",
    ".venv/bin/python",
    ".venv/bin/python3",
})
_APP_ROOT = Path(__file__).resolve().parents[2]


def _resolve_cross_platform_venv_python(command: str, base_dir: Path) -> str:
    """Map bundled ``.venv`` Python paths transparently across Windows and POSIX."""
    normalized = command.replace("\\", "/")
    if normalized not in _CROSS_PLATFORM_VENV_PYTHONS:
        return command
    if (base_dir / normalized).is_file():
        return command
    fallbacks = (
        (".venv/Scripts/python.exe",)
        if os.name == "nt"
        else (".venv/bin/python", ".venv/bin/python3")
    )
    for rel in fallbacks:
        if (base_dir / rel).is_file():
            return rel
    try:
        if base_dir.resolve() == _APP_ROOT and sys.executable and Path(sys.executable).is_file():
            return sys.executable
    except OSError:
        pass
    return command


def extension_argv(command: str, args: Sequence[str], *, base_dir: Path, path: str | None = None) -> list[str]:
    """Resolve a trusted extension's declared executable before handing it to the OS."""
    if not command or any("\0" in value for value in (command, *args)):
        raise ValueError("扩展命令为空或含有空字符")
    command = _resolve_cross_platform_venv_python(command, base_dir)
    if os.path.dirname(command) or Path(command).drive:
        command = str((base_dir / command).absolute())
    search = os.environ.get("PATH", "") if path is None else path
    directories = [entry for entry in search.split(os.pathsep) if os.path.isabs(entry)]
    resolved = which_without_cwd(command, path=os.pathsep.join(directories))
    if not resolved or not os.path.isabs(resolved):
        raise FileNotFoundError(f"未找到扩展可执行文件：{command}")
    argv = [resolved, *args]
    if os.name == "nt" and resolved.lower().endswith((".cmd", ".bat")):
        # Batch files are reparsed by cmd, which does not use CRT quote escaping.
        if (any(ch in value for value in argv for ch in '&|<>^%!"\r\n')
                or any(ch in arg for arg in args for ch in "()")):
            raise ValueError("Refusing unsafe shell metacharacters in .cmd/.bat arguments")
        interpreter = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe"
        if not interpreter.is_absolute() or not interpreter.is_file():
            raise FileNotFoundError("未找到系统命令解释器")
        return [str(interpreter), "/d", "/v:off", "/c", "call", *argv]
    return argv


def is_wsl_bash_stub(path: str | Path | None) -> bool:
    """Return True when *path* is a Windows WSL launcher stub rather than native Windows bash."""
    if os.name != "nt" or not path:
        return False
    norm = os.path.normcase(os.path.normpath(str(path))).replace("/", "\\")
    if not norm.endswith("\\bash.exe"):
        return False
    sys_root = os.path.normcase(os.path.normpath(os.environ.get("SystemRoot", r"C:\Windows"))).replace("/", "\\")
    wsl_dirs = (
        f"{sys_root}\\system32\\bash.exe",
        f"{sys_root}\\sysnative\\bash.exe",
        f"{sys_root}\\syswow64\\bash.exe",
    )
    if norm in wsl_dirs:
        return True
    return "\\microsoft\\windowsapps\\bash.exe" in norm


def which_shell(name: str, path: str | None = None, *, exclude_wsl_stub: bool = False) -> str | None:
    """Resolve a shell executable, preferring native Windows bash over the WSL stub."""
    if shutil.which is not _REAL_SHUTIL_WHICH:
        found = which_without_cwd(name, path=path)
        if exclude_wsl_stub and is_wsl_bash_stub(found):
            return None
        return found
    if os.name != "nt" or name not in {"bash", "sh"} or os.path.dirname(name) or ":" in name:
        found = which_without_cwd(name, path=path)
        if exclude_wsl_stub and is_wsl_bash_stub(found):
            return None
        return found
    search_path = os.environ.get("PATH", "") if path is None else path
    if not search_path:
        return None
    dirs = [entry for entry in search_path.split(os.pathsep) if entry and entry != "."]
    pathext = [ext for ext in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if ext]
    _, has_ext = os.path.splitext(name)
    candidates = [name] if has_ext else [name + ext for ext in pathext]
    wsl_fallback: str | None = None
    for directory in dirs:
        for candidate in candidates:
            full = os.path.join(directory, candidate)
            if os.path.isfile(full):
                if is_wsl_bash_stub(full):
                    if wsl_fallback is None:
                        wsl_fallback = full
                    continue
                return full
    return None if exclude_wsl_stub else wsl_fallback


def shell_argv(command: str, shell: str | None = None) -> tuple[str, list[str]]:
    name = shell or native_shell()
    if name not in SHELL_NAMES:
        raise ValueError(f"未知 Shell：{name}")
    use_cache = shutil.which is _REAL_SHUTIL_WHICH
    executable = _shell_paths.get(name) if use_cache else None
    if executable is None:
        executable = which_shell(name) or ''
        if use_cache:
            _shell_paths[name] = executable
    if not executable:
        raise FileNotFoundError(f"找不到 Shell：{name}；请使用运行环境中已提供的 Shell")
    if name == "cmd":
        # The caller uses create_subprocess_shell to retain cmd/CRT quoting.
        return name, [executable]
    if name in {"powershell", "pwsh"}:
        # Transport the approved source verbatim, without another cmd quoting layer.
        script = (
            "$ErrorActionPreference = 'Stop'\n"
            "$ProgressPreference = 'SilentlyContinue'\n"
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            "$OutputEncoding = [Console]::OutputEncoding\n"
            + command
            + "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }\n"
        )
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        return name, [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text", "-EncodedCommand", encoded]
    return name, [executable, "-c", command]
