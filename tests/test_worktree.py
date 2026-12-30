"""Git Worktree 并行隔离。

覆盖六层：slug 校验、会话持久化、git 判定、Worktree 全生命周期、工具层 explicit
cwd、以及 SubAgent 的 isolation:worktree 集成。

大部分测试需要一个真实 git 仓库——Worktree 是 git 的能力，mock 掉 git 就测不到
真实行为了。
"""
import asyncio
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from codepulse.agent.agent_tool import AgentTool, SubAgentHost
from codepulse.agent.agent_worktree import build_worktree_notice, run_in_worktree
from codepulse.conversation import Conversation
from codepulse.config import ProviderConfig
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.subagent import load_catalog, parse_definition, Source
from codepulse.task import Manager as TaskManager
from codepulse.tool import cwd_from_ctx, new_default_registry, resolve_path, with_cwd
from codepulse.worktree import (
    DEFAULT_SYMLINK_DIRS,
    ExitAction,
    ExitOptions,
    Manager,
    WorktreeHasChangesError,
    WorktreeSession,
    clear_session,
    flat_slug,
    has_unpushed_commits,
    has_worktree_changes,
    is_ephemeral,
    load_session,
    random_agent_name,
    resolve_head_sha_from_fs,
    run_git,
    save_session,
    unflat_slug,
    validate_slug,
)


# ── 脚手架 ────────────────────────────────────────────────────


def git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """一个带初始提交的真实 git 仓库。"""
    root = tmp_path / "repo"
    root.mkdir()
    git(["init", "-q"], root)
    git(["config", "user.email", "tester@example.com"], root)
    git(["config", "user.name", "tester"], root)
    (root / "main.txt").write_text("main", encoding="utf-8")
    git(["add", "-A"], root)
    git(["commit", "-qm", "init"], root)
    return root


@pytest.fixture
def repo_with_remote(repo: Path) -> Path:
    """带 origin 的仓库：sweep 的「未推送 commit」判定需要远端才有意义。"""
    origin = repo.parent / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], capture_output=True, check=True)
    git(["remote", "add", "origin", str(origin)], repo)
    git(["push", "-q", "-u", "origin", "HEAD"], repo)
    return repo


def write_agent(root: Path, name: str, body: str, **fields) -> Path:
    directory = root / ".codepulse" / "agents"
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {name}"]
    for key, value in fields.items():
        lines.append(f"{key}: {value}")
    lines += ["---", "", body]
    path = directory / f"{name}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


class ScriptedProvider:
    """按请求序号出脚本；同时记录每次请求收到的 ctx cwd。"""

    name = model = "fake"
    context_window = 100_000

    def __init__(self, script: list[list]) -> None:
        self.script = script
        self.requests = []
        self.ctx_cwds = []

    async def stream(self, request):
        index = min(len(self.requests), len(self.script) - 1)
        self.requests.append(request)
        self.ctx_cwds.append(cwd_from_ctx())
        for event in self.script[index]:
            if isinstance(event, Exception):
                raise event
            yield event


def make_host(provider, root: Path, *, permission_mode=None) -> SubAgentHost:
    host = SubAgentHost(provider=provider, registry=new_default_registry(root), cwd=str(root), system_prompt="父提示")
    if permission_mode is not None:
        host.permission_engine = PermissionEngine(root, mode=permission_mode)
    return host


# ── slug 校验 ─────────────────────────────────────────────────


def test_validate_slug_accepts_and_rejects():
    for name in ("alice", "team/alice", "v1.0", "a_b", "A-Z.9", "x" * 64):
        validate_slug(name)
    for bad in ("", "..", ".", "./x", "x/.", "a//b", "/x", "a/", "a b", "a;b", "x" * 65, "a/../b"):
        with pytest.raises(ValueError):
            validate_slug(bad)


def test_flat_and_ephemeral_names():
    assert flat_slug("team/alice") == "team+alice"
    assert unflat_slug("team+alice") == "team/alice"
    assert is_ephemeral("agent-a1b2c3d4") is True
    assert is_ephemeral("agent-a1b2c3") is False      # 少一位
    assert is_ephemeral("agent-aZZZZZZZ") is False    # 非 hex
    assert is_ephemeral("demo-feature") is False
    assert is_ephemeral("team/agent-a1b2c3d4") is False
    name = random_agent_name()
    assert is_ephemeral(name) and len(name) == len("agent-a") + 7


# ── 会话持久化 ────────────────────────────────────────────────


def test_session_roundtrip_and_atomic_write(tmp_path):
    path = tmp_path / ".codepulse" / "worktree_session.json"
    assert load_session(path) is None

    session = WorktreeSession("C:/work", "C:/work/.codepulse/worktrees/a", "a", "main", "abc123", "sess1")
    save_session(path, session)
    loaded = load_session(path)
    assert loaded == session
    assert '"original_cwd"' in path.read_text(encoding="utf-8")  # 字段名小写下划线
    assert not path.with_name(path.name + ".tmp").exists()       # 临时文件已清理

    clear_session(path)
    assert path.read_text(encoding="utf-8").strip() == "null"
    assert load_session(path) is None

    path.write_text("{ 坏 JSON", encoding="utf-8")
    with pytest.raises(ValueError, match="损坏"):
        load_session(path)


# ── git 判定 ──────────────────────────────────────────────────


def test_run_git_injects_noninteractive_env(repo):
    out = asyncio.run(run_git(repo, "rev-parse", "--abbrev-ref", "HEAD"))
    assert out in {"main", "master"}
    with pytest.raises(RuntimeError, match="失败"):
        asyncio.run(run_git(repo, "rev-parse", "--verify", "nope"))


def test_worktree_probe_failure_waits_for_sibling_cleanup(monkeypatch, tmp_path):
    from codepulse.worktree import git as worktree_git
    finished = []

    async def probe(path, command, *args):
        if command == "rev-list":
            raise RuntimeError("no repository")
        await asyncio.sleep(0.02)
        finished.append(command)
        return ""

    monkeypatch.setattr(worktree_git, "run_git", probe)
    assert asyncio.run(has_worktree_changes(tmp_path, "HEAD"))
    assert finished == ["status"]


def test_has_worktree_changes_detects_and_fails_closed(repo):
    assert asyncio.run(has_worktree_changes(repo, "HEAD")) is False
    (repo / "main.txt").write_text("changed", encoding="utf-8")
    assert asyncio.run(has_worktree_changes(repo, "HEAD")) is True

    git(["commit", "-qam", "second"], repo)
    assert asyncio.run(has_worktree_changes(repo, "HEAD")) is False
    assert asyncio.run(has_worktree_changes(repo, "HEAD~1")) is True   # 多了一个 commit
    # 目录不是仓库 → git 命令失败 → fail-closed
    assert asyncio.run(has_worktree_changes(repo.parent, "HEAD")) is True


def test_worktree_runtime_telemetry_does_not_hide_user_changes(repo):
    for name in ('sessions/turn/requests.jsonl', 'metrics/turns/' + 'a' * 64 + '.json'):
        path = repo / '.codepulse' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}', encoding='utf-8')
    assert asyncio.run(has_worktree_changes(repo, 'HEAD')) is False
    (repo / '.codepulse' / 'metrics' / 'turns' / 'analysis.txt').write_text('user work', encoding='utf-8')
    assert asyncio.run(has_worktree_changes(repo, 'HEAD')) is True


def test_tracked_files_inside_runtime_directories_still_prevent_cleanup(repo):
    name = 'b' * 64 + '.json'
    path = repo / '.codepulse' / 'metrics' / 'turns' / name
    path.parent.mkdir(parents=True)
    path.write_text('{}', encoding='utf-8')
    git(['add', '.codepulse/metrics/turns/' + name], repo)
    git(['commit', '-qm', 'tracked user data'], repo)
    assert asyncio.run(has_worktree_changes(repo, 'HEAD')) is False
    path.write_text('{"changed": true}', encoding='utf-8')
    assert asyncio.run(has_worktree_changes(repo, 'HEAD')) is True


def test_resolve_head_sha_from_fs_matches_git(repo):
    manager = Manager(repo)
    worktree = asyncio.run(manager.create("probe", "HEAD", manual=True))
    expected = git(["rev-parse", "HEAD"], Path(worktree.path)).stdout.strip()
    # 纯文件系统读（linked worktree 的 refs 在 commondir 指向的主仓库里）
    assert resolve_head_sha_from_fs(worktree.path) == expected
    assert resolve_head_sha_from_fs(repo) == git(["rev-parse", "HEAD"], repo).stdout.strip()
    assert resolve_head_sha_from_fs(repo / "not-a-worktree") is None


def test_has_unpushed_commits(repo_with_remote):
    assert asyncio.run(has_unpushed_commits(repo_with_remote)) is False
    (repo_with_remote / "main.txt").write_text("x", encoding="utf-8")
    git(["commit", "-qam", "local only"], repo_with_remote)
    assert asyncio.run(has_unpushed_commits(repo_with_remote)) is True


# ── Manager 构造 ──────────────────────────────────────────────


def test_manager_requires_git_root(repo, tmp_path):
    assert Manager(repo).worktree_dir == repo / ".codepulse" / "worktrees"
    with pytest.raises(ValueError, match="不是 git 仓库根目录"):
        Manager(tmp_path)
    with pytest.raises(ValueError):
        Manager(repo / "sub")


def test_manager_loads_and_invalidates_session(repo, capsys):
    session_file = repo / ".codepulse" / "worktree_session.json"
    gone = WorktreeSession(str(repo), str(repo / ".codepulse" / "worktrees" / "gone"), "gone", "main", "abc", "s1")
    save_session(session_file, gone)
    manager = Manager(repo)
    assert manager.current_session() is None
    assert "session worktree gone, cleared" in capsys.readouterr().err
    assert session_file.read_text(encoding="utf-8").strip() == "null"

    # 目录存在则保留
    worktree = asyncio.run(manager.create("keep", "HEAD", manual=True))
    save_session(session_file, WorktreeSession(str(repo), worktree.path, "keep", "main", "abc", "s2"))
    assert Manager(repo).current_session().worktree_name == "keep"


def test_manager_scans_existing_worktrees(repo):
    manager = Manager(repo)
    asyncio.run(manager.create("scanned", "HEAD", manual=True))
    fresh = Manager(repo)
    assert [item.name for item in fresh.list()] == ["scanned"]
    assert fresh.get("scanned").manual is True      # 扫描出来的非临时命名 → 不会被自动清理


def test_manager_recovers_corrupted_session_file(repo, capsys):
    session_file = repo / ".codepulse" / "worktree_session.json"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text("{ 坏", encoding="utf-8")
    manager = Manager(repo)
    assert manager.current_session() is None
    assert "会话文件损坏" in capsys.readouterr().err


# ── 创建 ──────────────────────────────────────────────────────


def test_create_layout_and_branch_names(repo):
    manager = Manager(repo)

    async def run():
        plain = await manager.create("alice", "HEAD", manual=True)
        nested = await manager.create("team/alice", "HEAD", manual=True)
        return plain, nested

    plain, nested = asyncio.run(run())
    assert Path(plain.path) == repo / ".codepulse" / "worktrees" / "alice"
    assert plain.branch == "worktree-alice"
    assert Path(nested.path) == repo / ".codepulse" / "worktrees" / "team+alice"
    assert nested.branch == "worktree-team+alice"
    branches = git(["branch", "--list"], repo).stdout
    assert "worktree-alice" in branches and "worktree-team+alice" in branches
    assert (Path(plain.path) / "main.txt").read_text(encoding="utf-8") == "main"
    assert plain.head_commit == git(["rev-parse", "HEAD"], repo).stdout.strip()


def test_create_fast_recovers_without_git(repo, monkeypatch):
    manager = Manager(repo)
    first = asyncio.run(manager.create("reuse", "HEAD", manual=True))
    manager.active.clear()

    calls: list[str] = []
    original = run_git

    async def spy(work_dir, *args):
        calls.append(" ".join(args))
        return await original(work_dir, *args)

    monkeypatch.setattr("codepulse.worktree.manager.run_git", spy)
    again = asyncio.run(manager.create("reuse", "HEAD", manual=True))
    assert calls == []                                  # 快速恢复不调任何 git 子进程
    assert again.head_commit == first.head_commit


def test_create_rejects_duplicate_and_bad_names(repo):
    manager = Manager(repo)
    asyncio.run(manager.create("dup", "HEAD", manual=True))
    with pytest.raises(ValueError, match="已存在"):
        asyncio.run(manager.create("dup", "HEAD", manual=True))
    with pytest.raises(ValueError):
        asyncio.run(manager.create("../etc", "HEAD", manual=True))
    assert not (repo / ".codepulse" / "etc").exists()


def test_create_cleans_up_when_git_fails(repo):
    manager = Manager(repo)
    with pytest.raises(RuntimeError):
        asyncio.run(manager.create("bad-base", "no-such-ref", manual=True))
    assert not (repo / ".codepulse" / "worktrees" / "bad-base").exists()
    assert "bad-base" not in manager.active


# ── 创建后设置 A/B/C/D ────────────────────────────────────────


def test_setup_copies_local_config_and_ignores_it(repo):
    (repo / ".codepulse").mkdir(parents=True, exist_ok=True)
    (repo / ".codepulse" / "settings.local.yaml").write_text("secret: 1", encoding="utf-8")
    manager = Manager(repo)
    worktree = asyncio.run(manager.create("cfg", "HEAD", manual=True))
    copied = Path(worktree.path) / ".codepulse" / "settings.local.yaml"
    assert copied.read_text(encoding="utf-8") == "secret: 1"
    # 复制过去的明文配置必须在 Worktree 里也是被 Git 忽略的。
    ignored = git(["check-ignore", "-q", ".codepulse/settings.local.yaml"],
                  Path(worktree.path), check=False)
    assert ignored.returncode == 0


def test_setup_does_not_enable_husky_hooks(repo):
    # 目录存在不等于用户同意执行仓库里的 hooks。
    (repo / ".husky").mkdir()
    (repo / ".husky" / "pre-commit").write_text("#!/bin/sh\n", encoding="utf-8")
    manager = Manager(repo)
    worktree = asyncio.run(manager.create("hooks", "HEAD", manual=True))
    configured = git(["config", "--get", "core.hooksPath"], Path(worktree.path),
                     check=False).stdout.strip()
    assert configured == ""


def test_setup_inherits_explicit_core_hooks_path(repo, monkeypatch):
    monkeypatch.setenv("CODEPULSE_WORKTREE_HOOKS", "inherit")
    hooks = repo / "tools" / "hooks"
    hooks.mkdir(parents=True)
    git(["config", "core.hooksPath", "tools/hooks"], repo)
    manager = Manager(repo)
    worktree = asyncio.run(manager.create("hooks", "HEAD", manual=True))
    configured = git(["config", "--get", "core.hooksPath"], Path(worktree.path),
                     check=False).stdout.strip()
    assert Path(configured).resolve() == hooks.resolve()


def test_hook_inheritance_reads_the_users_config_not_the_probe_sandbox(repo, monkeypatch):
    """回归：读配置必须走干净环境，否则读回的是我们自己注入的哨兵值。

    探测环境为了"仓库内容不能在探测时执行"往命令级配置里塞
    `core.hooksPath=<devnull>`。那条注入对 `git config --get` 同样生效——按
    "先匹配者胜"的顺序，它把用户的真实值盖掉了。于是 `_setup_git_hooks` 读到
    `nul`，再把 `nul` 当相对路径拼到仓库根上（`…\\repo\\nul`）写进 Worktree，
    用户显式配置的 hooks 目录反而丢了，Worktree 还多出一条指向非法路径的配置。
    """
    from codepulse.git_safety import config_environment, inspection_environment
    from codepulse.worktree.git import run_git_config

    injected = {"GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.hooksPath",
                "GIT_CONFIG_VALUE_0": "sandbox-value"}
    sandbox = inspection_environment(injected)
    count = int(sandbox["GIT_CONFIG_COUNT"])
    assert "sandbox-value" not in sandbox.values()
    assert [sandbox[f"GIT_CONFIG_KEY_{index}"] for index in range(count)].count("core.hooksPath") == 1
    clean = config_environment(injected)
    assert not any(name.startswith("GIT_CONFIG_") for name in clean)
    assert clean["GIT_TERMINAL_PROMPT"] == "0" and clean["NoDefaultCurrentDirectoryInExePath"] == "1"

    git(["config", "core.hooksPath", "tools/hooks"], repo)
    sandboxed = asyncio.run(run_git(repo, "config", "--get", "core.hooksPath")).strip()
    assert "tools/hooks" not in sandboxed, "探测环境已经不再注入哨兵值？这条用例的前提变了"
    assert asyncio.run(run_git_config(repo, "config", "--get", "core.hooksPath")).strip() == "tools/hooks"

    monkeypatch.setenv("CODEPULSE_WORKTREE_HOOKS", "inherit")
    from codepulse.worktree.setup import _setup_git_hooks

    target = repo / "inherited"
    target.mkdir()
    asyncio.run(_setup_git_hooks(repo, target, ()))
    inherited = git(["config", "--get", "core.hooksPath"], target, check=False).stdout.strip()
    assert Path(inherited) == (repo / "tools" / "hooks"), f"继承了哨兵值而不是用户配置：{inherited}"


def test_setup_symlinks_large_dirs(repo, capsys, tmp_path):
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "pkg.js").write_text("x", encoding="utf-8")
    manager = Manager(repo)
    worktree = asyncio.run(manager.create("links", "HEAD", manual=True))
    link = Path(worktree.path) / "node_modules"
    if link.is_symlink():
        assert link.resolve() == (repo / "node_modules").resolve()
    else:
        err = capsys.readouterr().err
        if "symlink node_modules" in err:
            pass    # 文档化的 best-effort 降级：失败必须留警告 ✓
        else:
            # 既不是链接也没有警告 = os.symlink 静默无效（返回成功但不创建任何东西）。
            # 正常 Windows 要么成链、要么抛 OSError 走警告分支；某些机器上安全软件 /
            # 文件系统过滤层会把链接创建**无声吞掉**。用独立探针区分：探针也静默失效
            # 就跳过（环境无法验证），探针正常则这是真回归。
            probe_target = tmp_path / "symlink-probe-target"
            probe_target.mkdir()
            probe_link = tmp_path / "symlink-probe-link"
            try:
                os.symlink(probe_target, probe_link, target_is_directory=True)
            except (OSError, NotImplementedError):
                pytest.fail("os.symlink 失败但 _symlink_large_dirs 没有留下警告")
            if os.path.islink(probe_link):
                pytest.fail("os.symlink 能创建链接，但 worktree 里没有链接且没有警告")
            pytest.skip("本机 os.symlink 静默无效（返回成功但不创建链接，mklink /D 同样被吞）："
                        "环境无法创建符号链接也无法触发失败路径，此用例在该环境不可验证")
    assert ".venv" in DEFAULT_SYMLINK_DIRS


def test_setup_copies_included_ignored_files(repo):
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    (repo / ".worktreeinclude").write_text("# 运行需要的本地文件\n*.env\n", encoding="utf-8")
    (repo / ".env").write_text("TOKEN=abc", encoding="utf-8")
    git(["add", ".gitignore", ".worktreeinclude"], repo)
    git(["commit", "-qm", "ignore"], repo)
    manager = Manager(repo)
    worktree = asyncio.run(manager.create("envs", "HEAD", manual=True))
    copied = Path(worktree.path) / ".env"
    assert copied.read_text(encoding="utf-8") == "TOKEN=abc"


def test_setup_failure_does_not_break_creation(repo, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("setup 挂了")

    monkeypatch.setattr("codepulse.worktree.setup._setup_git_hooks", boom)
    manager = Manager(repo)
    worktree = asyncio.run(manager.create("resilient", "HEAD", manual=True))
    assert Path(worktree.path).is_dir()          # 创建照常成功
    assert "resilient" in manager.active


# ── 进入与退出 ────────────────────────────────────────────────


def test_enter_does_not_change_process_cwd(repo):
    manager = Manager(repo)
    worktree = asyncio.run(manager.create("enter-me", "HEAD", manual=True))
    before = str(Path.cwd())

    async def run():
        return await manager.enter("enter-me")

    session = asyncio.run(run())
    assert str(Path.cwd()) == before                       # 不 chdir
    assert session.worktree_path == worktree.path
    assert session.worktree_name == "enter-me"
    assert session.original_cwd == before
    assert session.session_id and session.original_head_commit
    assert load_session(repo / ".codepulse" / "worktree_session.json").worktree_name == "enter-me"
    with pytest.raises(ValueError, match="没有这个 Worktree"):
        asyncio.run(manager.enter("nope"))


def test_exit_protects_changes_and_restores_cwd(repo):
    manager = Manager(repo)
    worktree = asyncio.run(manager.create("guard", "HEAD", manual=True))
    asyncio.run(manager.enter("guard"))
    (Path(worktree.path) / "new.txt").write_text("work", encoding="utf-8")

    with pytest.raises(WorktreeHasChangesError, match="未提交修改"):
        asyncio.run(manager.exit("guard", ExitAction.REMOVE, ExitOptions()))
    assert Path(worktree.path).is_dir()                    # 拒绝删除后目录还在

    # 退出前把进程 cwd 改乱，验证 exit 会切回 original_cwd
    original = str(Path.cwd())
    os.chdir(repo)
    report = asyncio.run(manager.exit("guard", ExitAction.REMOVE, ExitOptions(discard_changes=True)))
    os.chdir(original)
    assert report.removed is True and report.branch == "worktree-guard"
    assert not Path(worktree.path).exists()
    assert str(Path.cwd()) == original
    assert "worktree-guard" not in git(["branch", "--list"], repo).stdout    # 分支也删了
    assert manager.current_session() is None
    assert load_session(repo / ".codepulse" / "worktree_session.json") is None


def test_exit_requires_current_session_and_supports_keep(repo):
    manager = Manager(repo)
    asyncio.run(manager.create("one", "HEAD", manual=True))
    asyncio.run(manager.create("two", "HEAD", manual=True))
    with pytest.raises(ValueError, match="只能退出当前"):
        asyncio.run(manager.exit("one", ExitAction.KEEP, ExitOptions()))
    asyncio.run(manager.enter("one"))
    with pytest.raises(ValueError, match="只能退出当前"):
        asyncio.run(manager.exit("two", ExitAction.KEEP, ExitOptions()))
    report = asyncio.run(manager.exit("one", ExitAction.KEEP, ExitOptions()))
    assert report.removed is False and Path(report.path).is_dir()
    assert manager.get("one") is not None


def test_remove_allows_non_current_and_protects(repo):
    manager = Manager(repo)
    worktree = asyncio.run(manager.create("other", "HEAD", manual=True))
    (Path(worktree.path) / "dirty.txt").write_text("x", encoding="utf-8")
    with pytest.raises(WorktreeHasChangesError):
        asyncio.run(manager.remove("other", ExitOptions()))
    asyncio.run(manager.remove("other", ExitOptions(discard_changes=True)))
    assert manager.get("other") is None and not Path(worktree.path).exists()
    with pytest.raises(ValueError, match="没有这个 Worktree"):
        asyncio.run(manager.remove("other", ExitOptions(discard_changes=True)))


def test_auto_cleanup_branches(repo):
    manager = Manager(repo)
    manual = asyncio.run(manager.create("manual-one", "HEAD", manual=True))
    report = asyncio.run(manager.auto_cleanup("manual-one"))
    assert report.kept is True and report.path == manual.path     # 手动创建的不清理

    clean = asyncio.run(manager.create("agent-a1234567", "HEAD", manual=False))
    report = asyncio.run(manager.auto_cleanup("agent-a1234567"))
    assert report.kept is False and not Path(clean.path).exists()

    dirty = asyncio.run(manager.create("agent-abcdef0", "HEAD", manual=False))
    (Path(dirty.path) / "keep.txt").write_text("work", encoding="utf-8")
    report = asyncio.run(manager.auto_cleanup("agent-abcdef0"))
    assert report.kept is True and Path(report.path).is_dir() and report.branch == "worktree-agent-abcdef0"

    assert asyncio.run(manager.auto_cleanup("nope")).kept is False


# ── 过期清理 ──────────────────────────────────────────────────


def test_sweep_stale_three_layers(repo_with_remote):
    manager = Manager(repo_with_remote)

    async def prepare():
        # 1) 临时命名 + 无变更 → 应被清理
        stale = await manager.create("agent-a1111111", "HEAD", manual=False)
        # 2) 临时命名 + 有变更 → 保留
        dirty = await manager.create("agent-a2222222", "HEAD", manual=False)
        (Path(dirty.path) / "wip.txt").write_text("wip", encoding="utf-8")
        # 3) 手动命名 → 永不清理
        manual = await manager.create("demo", "HEAD", manual=True)
        # 4) 临时命名 + 未推送 commit → 保留
        unpushed = await manager.create("agent-a3333333", "HEAD", manual=False)
        (Path(unpushed.path) / "local.txt").write_text("local", encoding="utf-8")
        return stale, dirty, manual, unpushed

    stale, dirty, manual, unpushed = asyncio.run(prepare())
    git(["add", "-A"], Path(unpushed.path))
    git(["commit", "-qm", "local work"], Path(unpushed.path))
    # 让目录看起来过期
    old = time.time() - 48 * 3600
    for item in (stale, dirty, manual, unpushed):
        os.utime(item.path, (old, old))

    removed = asyncio.run(manager.sweep_stale(datetime.now() - timedelta(hours=24)))
    assert removed == ["agent-a1111111"]
    assert not Path(stale.path).exists()
    assert Path(dirty.path).is_dir() and Path(manual.path).is_dir() and Path(unpushed.path).is_dir()


def test_sweep_stale_skips_current_session_and_fresh_dirs(repo_with_remote):
    manager = Manager(repo_with_remote)

    async def prepare():
        current = await manager.create("agent-a4444444", "HEAD", manual=False)
        fresh = await manager.create("agent-a5555555", "HEAD", manual=False)
        await manager.enter("agent-a4444444")
        return current, fresh

    current, fresh = asyncio.run(prepare())
    old = time.time() - 48 * 3600
    os.utime(current.path, (old, old))
    os.utime(fresh.path, (old, old))

    # 当前会话目录即便过期也跳过；fresh 目录本身是新的（不改 mtime）→ 跳过
    os.utime(fresh.path, None)
    removed = asyncio.run(manager.sweep_stale(datetime.now() - timedelta(hours=24)))
    assert removed == []
    assert Path(current.path).is_dir() and Path(fresh.path).is_dir()


# ── 工具层 explicit cwd ───────────────────────────────────────


def test_resolve_path_semantics():
    absolute = str(Path.cwd() / "abs.txt")
    assert resolve_path("a/b.txt") == "a/b.txt"                 # 无 ctx：原样交给沙箱
    assert resolve_path(absolute) == absolute
    with with_cwd("/tmp/wt"):
        assert cwd_from_ctx() == "/tmp/wt"
        assert Path(resolve_path("a/b.txt")) == Path("/tmp/wt/a/b.txt")
        assert resolve_path(absolute) == absolute               # 绝对路径原样返回
        assert resolve_path("") == "/tmp/wt"
    assert cwd_from_ctx() is None
    with with_cwd(""):
        assert cwd_from_ctx() is None                            # 空值不改动


def test_six_core_tools_follow_ctx_cwd(repo):
    worktree = repo / ".codepulse" / "worktrees" / "manual"
    worktree.mkdir(parents=True)
    (worktree / "probe.txt").write_text("in-worktree", encoding="utf-8")
    (repo / "probe.txt").write_text("in-main", encoding="utf-8")
    registry = new_default_registry(repo)

    async def check():
        results = {}
        results["main"] = await registry.execute("read", {"path": "probe.txt"})
        with with_cwd(str(worktree)):
            results["read"] = await registry.execute("read", {"path": "probe.txt"})
            results["write"] = await registry.execute("write", {"path": "new.txt", "content": "written"})
            results["edit"] = await registry.execute("edit", {"path": "probe.txt", "old_string": "in-worktree", "new_string": "edited"})
            results["write_py"] = await registry.execute("write", {"path": "mod.py", "content": "def alpha():\n    return 1\n\ndef beta():\n    return 2\n"})
            results["outline"] = await registry.execute("read", {"path": "mod.py", "outline": True})
            results["edit_batch"] = await registry.execute("edit", {
                "path": "mod.py",
                "edits": [
                    {"old_string": "return 1", "new_string": "return 10"},
                    {"old_string": "return 2", "new_string": "return 20"},
                ],
            })
            results["find"] = await registry.execute("find", {"pattern": "*.txt"})
            results["search"] = await registry.execute("search", {"pattern": "edited"})
            results["run"] = await registry.execute("run", {"command": "cd" if os.name == "nt" else "pwd"})
        return results

    results = asyncio.run(check())
    assert "in-main" in results["main"].content
    assert "in-worktree" in results["read"].content
    assert (worktree / "new.txt").read_text(encoding="utf-8") == "written"
    assert not (repo / "new.txt").exists()
    assert "edited" in (worktree / "probe.txt").read_text(encoding="utf-8")
    assert "alpha" in results["outline"].content and "beta" in results["outline"].content
    assert not results["edit_batch"].is_error
    assert "return 10" in (worktree / "mod.py").read_text(encoding="utf-8")
    assert not (repo / "mod.py").exists()
    assert all("worktrees" in line for line in results["find"].content.splitlines())
    assert "edited" in results["search"].content and "worktrees" in results["search"].content
    assert "worktrees" in results["run"].content
    # ctx 注入不暴露工作目录参数；环境与退出码策略是显式执行参数。
    # read 保留缓存、代码结构大纲，以及严格的全表记录计数与数值极值查询。
    # run 多两个显式参数：run_in_background 与它的显示名 description（后台任务面板）。
    assert registry.get("read").parameters["properties"].keys() == {
        "path", "offset", "byte_offset", "limit", "force", "outline", "count_rows", "stat", "column"}
    assert registry.get("run").parameters["properties"].keys() == {
        "command", "shell", "timeout", "env", "expected_exit_codes", "run_in_background", "description"}


# ── subagent isolation ────────────────────────────────────────


def test_parse_definition_isolation(repo, capsys):
    valid = parse_definition("---\nname: w\ndescription: d\nisolation: worktree\n---\nb", "w.md", Source.PROJECT)
    assert valid.isolation == "worktree"
    default = parse_definition("---\nname: w\ndescription: d\n---\nb", "w.md", Source.PROJECT)
    assert default.isolation == ""
    bad = parse_definition("---\nname: w\ndescription: d\nisolation: docker\n---\nb", "w.md", Source.PROJECT)
    assert bad.isolation == "" and "unknown isolation" in capsys.readouterr().err


def test_build_worktree_notice():
    notice = build_worktree_notice("/repo", "/repo/.codepulse/worktrees/agent-a1")
    assert notice.startswith("<worktree-context>") and notice.rstrip().endswith("</worktree-context>")
    assert "/repo/.codepulse/worktrees/agent-a1" in notice and "- 父目录: /repo" in notice
    assert "read" in notice          # 提醒重新读取，避免用过时内容


def test_run_in_worktree_cleans_or_keeps(repo):
    manager = Manager(repo)
    kept_text = ""

    class Child:
        def __init__(self, write: bool) -> None:
            self.write = write
            self.seen_cwd = None

        async def run_to_completion(self, conversation, task, events=None):
            self.seen_cwd = cwd_from_ctx()
            if self.write:
                Path(self.seen_cwd, "out.txt").write_text("done", encoding="utf-8")
            return "子 Agent 结果"

    async def check():
        clean = await manager.create("agent-a1111111", "HEAD", manual=False)
        child = Child(write=False)
        text = await run_in_worktree(manager, "agent-a1111111", clean, child, Conversation(), "只读任务", parent_cwd=str(repo))
        assert text == "子 Agent 结果" and child.seen_cwd == clean.path
        assert not Path(clean.path).exists()          # 无变更 → 自动清理

        dirty = await manager.create("agent-a2222222", "HEAD", manual=False)
        child2 = Child(write=True)
        text2 = await run_in_worktree(manager, "agent-a2222222", dirty, child2, Conversation(), "写文件", parent_cwd=str(repo))
        assert "[Worktree 保留在" in text2 and "worktree-agent-a2222222" in text2
        assert (Path(dirty.path) / "out.txt").read_text(encoding="utf-8") == "done"
        return text2

    kept_text = asyncio.run(check())
    assert kept_text.startswith("子 Agent 结果")


def test_run_in_worktree_reports_kept_path_on_failure(repo):
    manager = Manager(repo)

    class Boom:
        async def run_to_completion(self, conversation, task, events=None):
            Path(cwd_from_ctx(), "partial.txt").write_text("half", encoding="utf-8")
            raise RuntimeError("子 Agent 崩了")

    async def check():
        worktree = await manager.create("agent-a3333333", "HEAD", manual=False)
        with pytest.raises(RuntimeError) as excinfo:
            await run_in_worktree(manager, "agent-a3333333", worktree, Boom(), Conversation(), "任务", parent_cwd=str(repo))
        return worktree, str(excinfo.value)

    worktree, message = asyncio.run(check())
    assert "子 Agent 崩了" in message and "Worktree 已保留" in message
    assert Path(worktree.path).is_dir()               # 做了一半的工作没被删


# ── Agent 工具的 isolation 分支 ───────────────────────────────


def _trusted_catalog(repo: Path):
    from codepulse.subagent.catalog import confirm_pending
    catalog = load_catalog(repo, user_dir=repo / "nouser", trust_path=repo.parent / "agent_trust.yaml")
    for item in list(catalog.pending):
        confirm_pending(catalog, item.name)
    return catalog


def test_agent_tool_isolated_run_keeps_main_dir_clean(repo):
    write_agent(repo, "wt-writer", "你是测试 Agent。", description="在 worktree 里写文件",
                permissionMode="acceptEdits", maxTurns="5", isolation="worktree")
    (repo / "scratch.txt").write_text("MAIN", encoding="utf-8")
    # 被要求覆盖的已有文件也必须存在于 HEAD，才能进入 Git 隔离副本。
    git(["add", "scratch.txt"], repo)
    git(["commit", "-qm", "add scratch fixture"], repo)
    catalog = _trusted_catalog(repo)
    provider = ScriptedProvider([
        [ToolCallComplete("a", "write", {"path": "scratch.txt", "content": "SUBAGENT"}), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("check", "verify_task", {"checks": [
            {"kind": "file_contains", "path": "scratch.txt", "contains": "SUBAGENT"}
        ]}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("已覆盖 scratch.txt"), StreamEnd()],
    ])
    manager = Manager(repo)
    host = make_host(provider, repo, permission_mode="acceptEdits")
    tool = AgentTool(catalog, TaskManager(), lambda: host, worktree_mgr=manager)

    result = asyncio.run(tool.execute({"prompt": "把 scratch.txt 覆盖为 SUBAGENT", "description": "测试", "subagent_type": "wt-writer"}))
    assert result.is_error is False
    assert "[Worktree 保留在" in result.content and "worktree-agent-a" in result.content
    # 主目录没被动过，改动落在副本里（AC16）
    assert (repo / "scratch.txt").read_text(encoding="utf-8") == "MAIN"
    worktrees = list((repo / ".codepulse" / "worktrees").iterdir())
    assert len(worktrees) == 1
    assert (worktrees[0] / "scratch.txt").read_text(encoding="utf-8") == "SUBAGENT"
    # 子 Agent 的工具调用在副本目录里跑，任务前贴了上下文通知
    assert provider.ctx_cwds[0] == str(worktrees[0])
    assert provider.requests[0].messages[0].content.startswith("<worktree-context>")
    # 子 Agent 的工作目录也是副本路径
    assert provider.requests[0].system.environment is not None


def test_agent_tool_isolated_run_cleans_when_clean(repo):
    write_agent(repo, "wt-reader", "你是只读 Agent。", description="只读", isolation="worktree")
    catalog = _trusted_catalog(repo)
    provider = ScriptedProvider([[TextDelta("读完了"), StreamEnd()]])
    manager = Manager(repo)
    tool = AgentTool(catalog, TaskManager(), lambda: make_host(provider, repo), worktree_mgr=manager)

    result = asyncio.run(tool.execute({"prompt": "读一下 main.txt", "description": "只读", "subagent_type": "wt-reader"}))
    assert result.content == "读完了"
    assert "[Worktree 保留在" not in result.content
    assert list((repo / ".codepulse" / "worktrees").iterdir()) == []      # 自动清理


def test_agent_tool_isolation_requires_manager(repo):
    write_agent(repo, "wt-writer", "body", description="写", isolation="worktree")
    catalog = _trusted_catalog(repo)
    tool = AgentTool(catalog, TaskManager(), lambda: make_host(ScriptedProvider([[TextDelta("x"), StreamEnd()]]), repo))
    result = asyncio.run(tool.execute({"prompt": "p", "description": "d", "subagent_type": "wt-writer"}))
    assert result.is_error and result.code == "worktree_unavailable"


def test_agent_tool_isolation_forces_inline(repo):
    """isolation 与 run_in_background 同时出现时走前台：副本的清理时机不该交给后台。"""
    write_agent(repo, "wt-writer", "body", description="写", isolation="worktree")
    catalog = _trusted_catalog(repo)
    provider = ScriptedProvider([[TextDelta("前台跑完"), StreamEnd()]])
    tool = AgentTool(catalog, TaskManager(), lambda: make_host(provider, repo), worktree_mgr=Manager(repo))
    result = asyncio.run(tool.execute({"prompt": "p", "description": "d", "subagent_type": "wt-writer", "run_in_background": True}))
    assert result.content == "前台跑完"          # 不是 async_launched JSON


def test_agent_tool_isolation_failure_mentions_worktree(repo):
    # acceptEdits 让写操作真的落盘；否则写入被拒 → 副本无变更 → 被自动清理，就测不到「保留」路径
    write_agent(repo, "wt-writer", "body", description="写", isolation="worktree", permissionMode="acceptEdits")
    catalog = _trusted_catalog(repo)
    provider = ScriptedProvider([
        [ToolCallComplete("a", "write", {"path": "half.txt", "content": "half"}), StreamEnd(stop_reason="tool_calls")],
        [RuntimeError("模型炸了")],
    ])
    tool = AgentTool(catalog, TaskManager(), lambda: make_host(provider, repo, permission_mode="acceptEdits"),
                     worktree_mgr=Manager(repo))
    result = asyncio.run(tool.execute({"prompt": "p", "description": "d", "subagent_type": "wt-writer"}))
    assert result.is_error and "模型炸了" in result.content and "Worktree 已保留" in result.content
    kept = list((repo / ".codepulse" / "worktrees").iterdir())
    assert len(kept) == 1 and (kept[0] / "half.txt").read_text(encoding="utf-8") == "half"


# ── TUI 集成 ──────────────────────────────────────────────────


class TuiProvider:
    name = model = "offline"
    context_window = 100_000

    def __init__(self, script: list[list]) -> None:
        self.script = script
        self.requests = []

    async def stream(self, request):
        index = min(len(self.requests), len(self.script) - 1)
        self.requests.append(request)
        for event in self.script[index]:
            yield event


def make_app(monkeypatch, repo: Path, provider, manager: Manager | None):
    from codepulse.tui.app import CodePulseApp

    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda config: provider)
    return CodePulseApp(
        [ProviderConfig("offline", "openai", "unused", "offline")],
        registry=new_default_registry(repo),
        subagent_catalog=load_catalog(repo, user_dir=repo / "nouser"),
        task_mgr=TaskManager(),
        worktree_mgr=manager,
    )


async def submit(app, pilot, text):
    from codepulse.tui.app import InputArea

    app.query_one("#input", InputArea).load_text(text)
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()


async def wait_for(pilot, predicate, timeout: float = 15.0) -> bool:
    """轮询等待条件成立。

    判定必须是廉价的（文件系统 / 对象属性）：export_screenshot 每次都要渲染整屏，
    放进轮询里会把事件循环占满，反而让 git 子进程拿不到调度。
    """
    waited = 0.0
    while waited < timeout:
        if predicate():
            return True
        await pilot.pause(0.05)
        waited += 0.05
    return predicate()


def screen_text(app) -> str:
    import html

    return html.unescape(app.export_screenshot()).replace("\xa0", " ")


def screen_lines(app) -> str:
    """截图里每个文本元素的内容，按顺序拼起来——失败时用它看清屏幕上到底有什么。"""
    import re

    return "\n".join(text for text in re.findall(r">([^<>]+)</text>", screen_text(app)) if text.strip())


def test_tui_worktree_commands(monkeypatch, repo):
    worktrees = repo / ".codepulse" / "worktrees"

    async def run():
        app = make_app(monkeypatch, repo, TuiProvider([[TextDelta("ok"), StreamEnd()]]), Manager(repo))
        async with app.run_test(size=(110, 34)) as pilot:
            from codepulse.tui.transcript import Transcript

            log = app.query_one("#log", Transcript)

            async def wait_for_output(before: int) -> bool:
                # 命令背后是真的 git 子进程：等 transcript 真的多出一条输出再截图
                return await wait_for(pilot, lambda: len(log.children) > before)

            await submit(app, pilot, "/worktree")
            assert "用法" in screen_text(app)

            before = len(log.children)
            await submit(app, pilot, "/worktree create demo")
            assert await wait_for(pilot, lambda: app.worktree_mgr.get("demo") is not None)
            assert await wait_for_output(before)
            screen = screen_text(app)
            # 断言的片段不能含空格：长路径会让 Rich 在词间换行，含空格的子串就匹配不到
            assert "已创建：" in screen, screen_lines(app)
            assert "worktree-demo" in screen

            await submit(app, pilot, "/worktree list")
            screen = screen_text(app)
            assert "demo" in screen and "[manual]" in screen and "worktree-demo" in screen

            before = len(log.children)
            await submit(app, pilot, "/worktree create ../etc")
            assert await wait_for_output(before)
            assert "不能包含" in screen_text(app), screen_lines(app)
            assert not (repo / ".codepulse" / "etc").exists()

            # 变更保护：有未提交修改时拒绝删除
            (worktrees / "demo" / "dirty.txt").write_text("x", encoding="utf-8")
            before = len(log.children)
            await submit(app, pilot, "/worktree remove demo")
            assert await wait_for_output(before)
            assert "未提交修改" in screen_text(app), screen_lines(app)
            assert (worktrees / "demo").is_dir()

            before = len(log.children)
            await submit(app, pilot, "/worktree remove demo --discard")
            assert await wait_for(pilot, lambda: app.worktree_mgr.get("demo") is None)
            assert await wait_for_output(before)
            assert "已删除" in screen_text(app), screen_lines(app)
    asyncio.run(run())


def test_tui_worktree_enter_injects_cwd_into_tool_calls(monkeypatch, repo):
    async def run():
        provider = TuiProvider([
            [ToolCallComplete("a", "read", {"path": "probe.txt"}), StreamEnd(stop_reason="tool_calls")],
            [TextDelta("读到了"), StreamEnd()],
            [ToolCallComplete("b", "read", {"path": "probe.txt"}), StreamEnd(stop_reason="tool_calls")],
            [TextDelta("主目录没有这个文件"), StreamEnd()],
        ])
        app = make_app(monkeypatch, repo, provider, Manager(repo))
        async with app.run_test(size=(110, 34)) as pilot:
            assert app.effective_cwd() == str(repo)
            await submit(app, pilot, "/worktree create cwd-test")
            assert await wait_for(pilot, lambda: app.worktree_mgr.get("cwd-test") is not None)
            (repo / ".codepulse" / "worktrees" / "cwd-test" / "probe.txt").write_text("in-worktree-only", encoding="utf-8")

            await submit(app, pilot, "/worktree enter cwd-test")
            assert await wait_for(pilot, lambda: app.active_cwd != "")
            assert app.active_cwd == str(repo / ".codepulse" / "worktrees" / "cwd-test")
            assert app.effective_cwd() == app.active_cwd

            await submit(app, pilot, "读一下 probe.txt")
            assert await wait_for(pilot, lambda: len(provider.requests) >= 2)
            result = provider.requests[1].messages[-1].tool_results[0]
            assert "in-worktree-only" in result.content          # 相对路径解析到副本里

            await submit(app, pilot, "/worktree exit")
            assert await wait_for(pilot, lambda: app.active_cwd == "")
            assert app.effective_cwd() == str(repo)
            # 退出后再读同一个相对路径：主目录没有这个文件
            await submit(app, pilot, "再读一次 probe.txt")
            assert await wait_for(pilot, lambda: len(provider.requests) >= 4)
            assert provider.requests[3].messages[-1].tool_results[0].is_error is True
    asyncio.run(run())


def test_tui_recovers_worktree_session_on_startup(monkeypatch, repo):
    async def run():
        manager = Manager(repo)
        worktree = await manager.create("resumed", "HEAD", manual=True)
        await manager.enter("resumed")
        app = make_app(monkeypatch, repo, TuiProvider([[TextDelta("ok"), StreamEnd()]]), Manager(repo))
        # 新实例读到上次没结束的会话 → 直接恢复到那个副本
        assert app.active_cwd == worktree.path
        async with app.run_test(size=(110, 34)) as pilot:
            await submit(app, pilot, "/worktree list")
            assert "[active]" in screen_text(app)
    asyncio.run(run())


def test_tui_degrades_without_worktree_manager(monkeypatch, repo):
    async def run():
        app = make_app(monkeypatch, repo, TuiProvider([[TextDelta("ok"), StreamEnd()]]), None)
        async with app.run_test(size=(110, 34)) as pilot:
            await submit(app, pilot, "/worktree list")
            assert "功能未启用" in screen_text(app), screen_lines(app)
            assert app.effective_cwd() == str(repo)
    asyncio.run(run())


def test_worktree_core_tools_handle_deep_paths(repo):
    from codepulse.mutations import win_long_path

    worktree = repo / ".codepulse" / "worktrees" / "deep"
    nested = worktree / ("sub_" + "x" * max(16, 210 - len(str(worktree))))
    win_long_path(nested).mkdir(parents=True, exist_ok=True)
    registry = new_default_registry(repo)

    async def check():
        with with_cwd(str(worktree)):
            rel = f"{nested.name}/deep_file.py"
            wrote = await registry.execute("write", {"path": rel, "content": "def f():\n    return 1\n"})
            assert not wrote.is_error
            edited = await registry.execute("edit", {"path": rel, "old_string": "return 1", "new_string": "return 2"})
            assert not edited.is_error
            read_res = await registry.execute("read", {"path": rel})
            assert not read_res.is_error and "return 2" in read_res.content
            outline = await registry.execute("read", {"path": rel, "outline": True})
            assert not outline.is_error and "f" in outline.content

    asyncio.run(check())
    assert "return 2" in win_long_path(nested / "deep_file.py").read_text(encoding="utf-8")


def test_remove_path_aborts_before_branch_or_metadata_cleanup_when_rmtree_fails(repo, monkeypatch):
    import shutil
    import codepulse.worktree.manager as wm

    manager = Manager(repo)
    worktree = asyncio.run(manager.create("keep-branch", "HEAD", manual=True))
    wt_path = Path(worktree.path)
    meta_file = manager.metadata_dir / f"{wt_path.name}.json"
    assert meta_file.is_file()

    pruned = []

    async def failing_git(root, *args):
        if args and args[0] == "worktree" and args[1] == "remove":
            raise RuntimeError("locked")
        if args == ("worktree", "prune"):
            pruned.append(args)
            return ""
        raise AssertionError(f"unexpected git call after rmtree failure: {args}")

    def failing_rmtree(p, *args, **kwargs):
        raise PermissionError("file in use")

    monkeypatch.setattr(wm, "run_git", failing_git)
    monkeypatch.setattr(shutil, "rmtree", failing_rmtree)

    with pytest.raises(RuntimeError, match="无法彻底删除 Worktree 目录"):
        asyncio.run(manager._remove_path(wt_path, worktree.branch))

    assert pruned == [("worktree", "prune")]
    assert wt_path.exists()
    assert meta_file.is_file()
    assert worktree.branch in git(["branch", "--list"], repo).stdout
