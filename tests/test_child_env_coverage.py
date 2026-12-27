"""子进程环境口径的覆盖守卫与端到端验证。

为什么需要「守卫」而不是再补几个用例：凭据外带的入口不是某一个函数，而是
**每一处新写的 ``subprocess.Popen``**。上一轮把五处接上了过滤，但同一批里
``terminal_capture`` 承载用户命令的 conhost、``document_layout`` 的 LibreOffice、
``automation.runner`` 的无人值守执行器都还继承着整份宿主环境——功能都能跑，
链路上却漏着口子。所以这里用 AST 扫描把「必须显式声明环境」变成一条会失败的
约束，新加的子进程要么传 ``env``，要么进豁免表并写明理由。

豁免表按「文件 + 所在函数 + 条数」登记，条数会跟着代码增长；新增一处未传环境
的调用、或改完代码忘了删豁免，测试都会红。
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "codepulse"

# 子进程分三档，见 `codepulse.child_env`：
#   runtime_environment()  白名单，给不可信的第三方可执行代码
#   filtered_environment() 全继承剔凭据，给用户批准的命令 / 自身 worker
#   task_environment()     剔凭据 + 配置 ${VAR} 显式引用，给无人值守入口
ENV_FACTORIES = ("runtime_environment", "filtered_environment", "task_environment")

# 单一口径的文件：这些文件里的子进程只有一个语义，换成别的档一定是写错了。
# 只做「出现过哪个名字」的粗检；具体是否落到调用上由
# `test_every_subprocess_call_declares_an_environment` 保证。
SINGLE_POLICY = {
    "terminal_capture.py": "filtered_environment",
    "documents/document_layout.py": "runtime_environment",
    "automation/runner.py": "task_environment",
    "automation/startup.py": "runtime_environment",
    "documents/pdf_probe.py": "filtered_environment",
    "documents/document_validation.py": "filtered_environment",
    "tool/search_worker.py": "filtered_environment",
    "tui/clipboard_image.py": "runtime_environment",
    # Hook 与 Skill 都是过了信任门的本机脚本（没确认的根本不加载），按用户
    # 自己的代码对待：全继承只剔凭据。白名单会砍掉它们依赖的自定义变量，
    # 表现为"脚本行为不对"而没有任何错误提示。
    "hook/executor.py": "filtered_environment",
    "tool/skill_tool.py": "filtered_environment",
    # MCP server 是 npm/PyPI 上的第三方包，没有信任门可过，只能给白名单；
    # 它需要的那几个由 server 自己的 `env:` 声明（支持 ${VAR} 展开）。
    "mcp/client.py": "runtime_environment",
}

# 允许不传 env 的调用：(相对路径, 所在函数) → (允许条数, 理由)。
# 「允许条数」让同一个函数里新增第二处未传参调用时仍然会失败。
EXEMPT: dict[tuple[str, str], tuple[int, str]] = {
    ("automation/__main__.py", "main"): (
        1,
        "playwright install chromium 要读 PLAYWRIGHT_BROWSERS_PATH；"
        "剔除它会把浏览器装到另一个位置，属于用户可见的功能变更",
    ),
    ("team/pane.py", "command"): (
        1,
        "tmux / it2 的环境由 tmux server 决定，传 env 不生效；"
        "被拉起的进程是 python -m codepulse --teammate（自身模块），"
        "它内部的工具链另有过滤",
    ),
}

_SUBPROCESS_CALLS = {"Popen", "run", "call", "check_call", "check_output"}
_ASYNCIO_CALLS = {"create_subprocess_exec", "create_subprocess_shell"}


def _owner_name(node: ast.Call) -> str:
    if not isinstance(node.func, ast.Attribute):
        return ""
    value = node.func.value
    if isinstance(value, ast.Attribute):
        return value.attr
    if isinstance(value, ast.Name):
        return value.id
    return ""


def _iter_os_calls(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))

    def walk(node: ast.AST, stack: list[str]):
        for child in ast.iter_child_nodes(node):
            inner = (stack + [child.name]
                     if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else stack)
            if isinstance(child, ast.Call):
                owner = _owner_name(child)
                method = child.func.attr if isinstance(child.func, ast.Attribute) else ""
                # `asyncio.run` 是事件循环入口，不是子进程；只有
                # create_subprocess_* 才落在 asyncio 名下。
                is_os = ((owner == "subprocess" and method in _SUBPROCESS_CALLS)
                         or (owner == "asyncio" and method in _ASYNCIO_CALLS))
                if is_os:
                    yield child, (".".join(stack) if stack else "<module>")
            yield from walk(child, inner)

    yield from walk(tree, [])


def _declares_env(node: ast.Call) -> bool:
    return any(keyword.arg == "env" or keyword.arg is None for keyword in node.keywords)


def _sources() -> list[Path]:
    return sorted(SOURCE.rglob("*.py"))


# ─── 守卫 ────────────────────────────────────────────────────────────────

def test_every_subprocess_call_declares_an_environment():
    """任何子进程调用都要显式给 env，或在豁免表里说明理由。"""
    seen: dict[tuple[str, str], int] = {}
    offenders: list[str] = []
    for path in _sources():
        relative = path.relative_to(SOURCE).as_posix()
        for node, function in _iter_os_calls(path):
            if _declares_env(node):
                continue
            key = (relative, function)
            seen[key] = seen.get(key, 0) + 1
            if key not in EXEMPT:
                offenders.append(f"{relative}:{node.lineno} in {function}()")
    assert not offenders, (
        "以下子进程没有声明环境，会继承整份宿主环境（含凭据）：\n  "
        + "\n  ".join(offenders)
        + "\n要么传 child_env 里的某个环境构造器，要么在 EXEMPT 里写明豁免理由。"
    )
    mismatched = [
        f"{path}::{function} 实际 {count} 处，豁免表写 {EXEMPT[(path, function)][0]} 处"
        for (path, function), count in seen.items()
        if (path, function) in EXEMPT and EXEMPT[(path, function)][0] != count
    ]
    assert not mismatched, "豁免条数过期（新增了未传 env 的调用）：\n  " + "\n  ".join(mismatched)


def test_qt_processes_declare_their_environment_too():
    """Qt 的 QProcess 默认继承整份环境，AST 扫不到，得单独管。

    `QProcess` 不经过 `subprocess`，所以前面的守卫看不见它；而它默认就是
    `QProcessEnvironment.systemEnvironment()`——第三方 CLI（codex）直接继承
    宿主凭据的那条路就在这里。
    """
    problems = []
    for path in _sources():
        text = path.read_text(encoding="utf-8")
        if "QProcess(" in text and "setProcessEnvironment(" not in text:
            problems.append(path.relative_to(SOURCE).as_posix())
    assert not problems, (
        "这些文件起了 QProcess 却没有设置进程环境，会继承整份宿主环境：\n  "
        + "\n  ".join(problems)
        + "\n用 child_env 的某一档构造 QProcessEnvironment 后 setProcessEnvironment()。"
    )


def test_exemption_table_has_no_stale_entries():
    """代码已经补上 env 的，豁免项必须删掉，否则表会慢慢变成噪声。"""
    live = set()
    for path in _sources():
        relative = path.relative_to(SOURCE).as_posix()
        for node, function in _iter_os_calls(path):
            if not _declares_env(node):
                live.add((relative, function))
    assert not sorted(set(EXEMPT) - live), f"豁免表里这些已经不需要了：{sorted(set(EXEMPT) - live)}"


def test_key_files_use_one_agreed_policy():
    """单一口径的文件不能混入别的档：混用说明这里的环境语义没想清楚。"""
    problems = []
    for relative, wanted in SINGLE_POLICY.items():
        text = (SOURCE / relative).read_text(encoding="utf-8")
        if wanted not in text:
            problems.append(f"{relative} 没有使用 {wanted}")
        for other in ENV_FACTORIES:
            if other != wanted and other in text:
                problems.append(f"{relative} 同时出现了 {other}，应为单一 {wanted}")
    assert not problems, "\n".join(problems)


# ─── 三档口径本身的行为 ──────────────────────────────────────────────────

def test_runtime_environment_hides_credentials_but_keeps_launchers():
    from codepulse.child_env import runtime_environment

    base = {
        "PATH": "/usr/bin", "APPDATA": r"C:\Users\u\AppData\Roaming",
        "LOCALAPPDATA": r"C:\Users\u\AppData\Local", "TEMP": "/tmp",
        "OPENAI_API_KEY": "sk-live-1", "GH_TOKEN": "ghp_x",
        "AWS_SECRET_ACCESS_KEY": "x", "SOMETHING_RANDOM": "y",
        "DISPLAY": ":0", "XDG_RUNTIME_DIR": "/run/user/1000",
    }
    env = runtime_environment(base)
    expected = {"PATH", "APPDATA", "LOCALAPPDATA", "TEMP", "DISPLAY", "XDG_RUNTIME_DIR"}
    if os.name == "nt":
        expected.add("NoDefaultCurrentDirectoryInExePath")
        assert env["NoDefaultCurrentDirectoryInExePath"] == "1"
    assert set(env) == expected
    # 缺了 APPDATA 在 Windows 上 npm / npx 直接起不来，白名单必须留它。
    assert env["APPDATA"]


def test_task_environment_keeps_only_referenced_credentials(tmp_path):
    """配置里写 ${VAR} 就是显式授权；没写到的凭据照旧剔除。"""
    from codepulse.child_env import task_environment

    config = tmp_path / "config.yaml"
    config.write_text(
        "providers:\n- api_key: ${MY_GATEWAY_KEY}\n  headers:\n    Authorization: Bearer ${MY_TOKEN}\n",
        encoding="utf-8",
    )
    base = {
        "PATH": "/usr/bin", "MY_GATEWAY_KEY": "k1", "MY_TOKEN": "t1",
        "OPENAI_API_KEY": "sk-should-not-leak", "AWS_SECRET_ACCESS_KEY": "nope",
    }
    env = task_environment((config,), base)
    assert env["MY_GATEWAY_KEY"] == "k1" and env["MY_TOKEN"] == "t1"
    assert "OPENAI_API_KEY" not in env and "AWS_SECRET_ACCESS_KEY" not in env
    assert env["PATH"] == "/usr/bin"


def test_task_environment_survives_a_missing_config(tmp_path):
    """定时任务不能在配置文件缺失时直接失败——读不到等于没声明。"""
    from codepulse.child_env import task_environment

    expected = {"PATH": "/usr/bin"}
    if os.name == "nt":
        expected["NoDefaultCurrentDirectoryInExePath"] = "1"
    assert task_environment((tmp_path / "nope.yaml",),
                            {"PATH": "/usr/bin", "A_TOKEN": "x"}) == expected


def test_config_search_paths_covers_the_user_level_file(tmp_path, monkeypatch):
    """key 只写在 `~/.codepulse/config.yaml` 是最常见的用法。

    只扫项目级配置时 `referenced_env_names` 读到空集，无人值守任务就会
    "配置里明明写了却拿不到 key"——交互式会话正常、定时任务静默失败。
    """
    from codepulse import userdirs
    from codepulse.child_env import config_search_paths, task_environment

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(userdirs, "home", lambda: home)
    (home / "config.yaml").write_text("models:\n- api_key: ${MY_GATEWAY_KEY}\n", encoding="utf-8")

    project = tmp_path / "project"
    project.mkdir()

    project_path, user_path = config_search_paths(project)
    assert project_path == project / ".codepulse" / "config.yaml"
    assert user_path == home / "config.yaml"
    assert task_environment((project_path, user_path),
                            {"PATH": "/usr/bin", "MY_GATEWAY_KEY": "k1",
                             "OPENAI_API_KEY": "sk-leak"})["MY_GATEWAY_KEY"] == "k1"


def test_unattended_entries_scan_both_config_layers():
    """硬编码 `project/.codepulse/config.yaml` 会让用户级用法失效。

    这两个入口没有确认框可问，测试也最容易漏——所以直接在源码层钉住：
    必须走 `config_search_paths`，不许自己拼路径。
    """
    for relative in ("automation/runner.py",):
        text = (SOURCE / relative).read_text(encoding="utf-8")
        assert "config_search_paths" in text, f"{relative} 没有扫用户级配置"
        assert '".codepulse"' not in text, f"{relative} 自己拼了项目级路径"


def test_referenced_env_names_ignores_plain_text(tmp_path):
    from codepulse.child_env import referenced_env_names

    config = tmp_path / "config.yaml"
    config.write_text("a: ${ONE}\nb: ${TWO}\nc: $NOT_A_REF\nd: ${lower_case}\n", encoding="utf-8")
    assert referenced_env_names(config) == {"ONE", "TWO", "lower_case"}


def test_config_and_child_env_share_the_reference_syntax():
    """两处各写一份正则就会有一天对不上：配置展开放行、子进程过滤不放行。"""
    from codepulse import config
    from codepulse.child_env import ENV_REF_PATTERN

    assert config._ENV_VAR_PATTERN is ENV_REF_PATTERN


# ─── 真实子进程：端到端 ──────────────────────────────────────────────────

def _probe_child(env: dict[str, str], names: tuple[str, ...]) -> dict[str, str | None]:
    script = "import json,os,sys;print(json.dumps({n: os.environ.get(n) for n in sys.argv[1:]}))"
    result = subprocess.run([sys.executable, "-c", script, *names],
                            capture_output=True, text=True, timeout=60, env=env)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_children_really_cannot_see_host_credentials(tmp_path):
    """把口径落到真实进程上：不是「函数返回里没有」，而是「子进程读不到」。"""
    from codepulse.child_env import filtered_environment, task_environment

    names = ("OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "PATH")
    base = dict(os.environ)
    base.update({"OPENAI_API_KEY": "sk-live-should-not-leak",
                 "AWS_SECRET_ACCESS_KEY": "should-not-leak"})

    got = _probe_child(filtered_environment(base), names)
    assert got["OPENAI_API_KEY"] is None and got["AWS_SECRET_ACCESS_KEY"] is None
    assert got["PATH"], "过滤把 PATH 也砍掉了，子进程会起不来"

    config = tmp_path / "config.yaml"
    config.write_text("providers:\n- api_key: ${OPENAI_API_KEY}\n", encoding="utf-8")
    allowed = _probe_child(task_environment((config,), base), names)
    # 配置显式引用 → 放行；没引用的 AWS 仍然不可见。
    assert allowed["OPENAI_API_KEY"] == "sk-live-should-not-leak"
    assert allowed["AWS_SECRET_ACCESS_KEY"] is None


def test_runtime_environment_lets_a_real_launcher_start():
    """白名单不能把子进程饿死：真实起一个 process，确认 PATH/TEMP 够用。"""
    from codepulse.child_env import runtime_environment

    result = subprocess.run([sys.executable, "-c", "print('ok')"],
                            capture_output=True, text=True, timeout=60,
                            env=runtime_environment())
    assert result.returncode == 0 and result.stdout.strip() == "ok"


def test_winpty_cleanup_uses_only_system_environment(monkeypatch, tmp_path):
    from codepulse.server import _winpty_host as host

    root = str(tmp_path / "Win")
    monkeypatch.setenv("SystemRoot", root)
    monkeypatch.setenv("AUDIT_SENTINEL_TOKEN", "synthetic")
    seen = []
    monkeypatch.setattr(host.subprocess, "run", lambda argv, **kw: seen.append((argv, kw)))
    host._kill_tree(0)
    assert not seen
    host._kill_tree(123)
    assert len(seen) == 1
    argv, kwargs = seen[0]
    assert kwargs["env"] == {"SystemRoot": root}
    assert argv == [os.path.join(root, "System32", "taskkill.exe"), "/PID", "123", "/T", "/F"]
    assert kwargs["timeout"] == 3.0
