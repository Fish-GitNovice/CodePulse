"""Structured Git operations shared by Agent tools and the desktop controls."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
from typing import Any

from .git_safety import _filter_overrides, config_environment, git_executable, inspection_environment
from .git_specs import remote_target, validate_git
from .permission.rule import secret_file_name
from .permission.sandbox import PathSandbox, SandboxViolation
from .process_runtime import run_process
from .public_http import public_target_async
from .safe_paths import is_link, plain_child
from .secret_guard import redact

_SECRET_DIFF_EXCLUDES: tuple[str, ...] = (
    ":(exclude,icase,glob)**/.env",
    ":(exclude,icase,glob)**/.envrc",
    ":(exclude,icase,glob)**/.htpasswd",
    ":(exclude,icase,glob)**/.git-credentials",
    ":(exclude,icase,glob)**/.netrc",
    ":(exclude,icase,glob)**/_netrc",
    ":(exclude,icase,glob)**/.npmrc",
    ":(exclude,icase,glob)**/.pypirc",
    ":(exclude,icase,glob)**/credentials.json",
    ":(exclude,icase,glob)**/.aws/credentials",
    ":(exclude,icase,glob)**/.docker/config.json",
    ":(exclude,icase,glob)**/.ssh/config",
    ":(exclude,icase,glob)**/.kube/config",
    ":(exclude,icase,glob)**/.codepulse.yaml",
    ":(exclude,icase,glob)**/.codepulse/config.yaml",
    ":(exclude,icase,glob)**/.codepulse/config.json",
    ":(exclude,icase,glob)**/.codepulse/settings.local.yaml",
    ":(exclude,icase,glob)**/.codepulse/settings.local.json",
    ":(exclude,icase,glob)**/id_rsa",
    ":(exclude,icase,glob)**/id_dsa",
    ":(exclude,icase,glob)**/id_ecdsa",
    ":(exclude,icase,glob)**/id_ed25519",
    ":(exclude,icase,glob)**/id_ed25519_sk",
    ":(exclude,icase,glob)**/id_ecdsa_sk",
    ":(exclude,icase,glob)**/privkey.pem",
    ":(exclude,icase,glob)**/id_rsa.pem",
    ":(exclude,icase,glob)**/terraform.tfstate",
    ":(exclude,icase,glob)**/terraform.tfstate.backup",
    ":(exclude,icase,glob)**/secrets.json",
    ":(exclude,icase,glob)**/secrets.yaml",
    ":(exclude,icase,glob)**/secrets.yml",
    ":(exclude,icase,glob)**/secret.json",
    ":(exclude,icase,glob)**/secret.yaml",
    ":(exclude,icase,glob)**/secret.yml",
    ":(exclude,icase,glob)**/*.p12",
    ":(exclude,icase,glob)**/*.pfx",
    ":(exclude,icase,glob)**/*.jks",
)
_DIFF_HEADER_RE = re.compile(r'^diff --git (?:"a/(.+?)"|a/(.+?)) (?:"b/(.+?)"|b/(.+?))$')


def _filter_secret_diff_sections(patch: str) -> str:
    """Redact any diff section whose old or new path matches ``secret_file_name``."""
    if not patch:
        return patch
    lines = patch.splitlines(keepends=True)
    out: list[str] = []
    omitted = False
    for line in lines:
        if line.startswith("diff --git "):
            head = line.rstrip("\r\n")
            match = _DIFF_HEADER_RE.match(head)
            if match:
                old_path = match.group(1) or match.group(2) or ""
                new_path = match.group(3) or match.group(4) or ""
                if secret_file_name(old_path) is not None or secret_file_name(new_path) is not None:
                    out.append(head + "\n[已省略凭据文件差异]\n")
                    omitted = True
                    continue
            omitted = False
        if not omitted:
            out.append(line)
    return "".join(out)

class GitError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _decode(data: bytes) -> str:
    return data.decode('utf-8', 'replace')


def _redact(text: str) -> str:
    text = re.sub(r'(?i)((?:https?|ssh|git)://)[^/\s]+@', r'\1***@', text)
    text = re.sub(r'(?i)((?:https?|ssh|git)://[^\s?#]+)[?#]\S+', r'\1?***', text)
    return redact(text)[0]


def _remove_tree(path: Path) -> None:
    """Windows 上 Git 的对象文件是只读的，shutil 默认删不掉，先摘掉只读位再重试。"""
    def retry(function, target, _error):
        os.chmod(target, stat.S_IWRITE)
        function(target)
    shutil.rmtree(path, onerror=retry)


# 应用自己的落盘目录（会话、检查点备份、设置）。它们从不属于项目内容。
INTERNAL_PATHS = ('.codepulse/',)


def is_internal_path(name: str) -> bool:
    return any(name == value.rstrip('/') or name.startswith(value) for value in INTERNAL_PATHS)


# shutil.which('git') 是全 PATH 扫描，而 execute_git 每个 Git 工具调用都会构建
# GitRepository——按进程缓存结果（2026-11-19 性能审计）。没找到时空串也会被
# 缓存：用户中途装好 Git 需要重启应用生效，这与"PATH 在进程内不变"一致。
_git_executable_cache = None


def _git_executable() -> str | None:
    global _git_executable_cache
    if _git_executable_cache is None:
        try:
            _git_executable_cache = git_executable()
        except FileNotFoundError:
            _git_executable_cache = ''
    return _git_executable_cache or None


_GIT_GLOBAL_VALUE_FLAGS = frozenset({
    '-c', '-C', '--git-dir', '--work-tree', '--namespace', '--config-env', '--super-prefix',
})


def _extract_git_verb(arguments: tuple[str, ...]) -> str:
    idx = 0
    while idx < len(arguments):
        tok = arguments[idx]
        if tok == '--':
            return ''
        if tok in _GIT_GLOBAL_VALUE_FLAGS:
            idx += 2
            continue
        if tok.startswith('-'):
            idx += 1
            continue
        return tok
    return ''


def _clean_path_segment(segment: str) -> str:
    # Strip NTFS alternate data stream suffixes (e.g. .git::$DATA) and trailing dots/spaces.
    base = segment.split(':', 1)[0]
    return base.rstrip(' .').casefold()


class GitRepository:
    def __init__(self, cwd: str | Path, sandbox: PathSandbox):
        self.cwd, self.sandbox = Path(cwd).resolve(), sandbox
        self.executable = _git_executable()

    async def call(self, root: Path, *arguments: str, read_only: bool = True,
                   stdin: bytes | None = None, timeout: float = 30, limit: int = 120000,
                   literal_pathspecs: bool = True, allow_hooks: bool = False):
        if not self.executable:
            raise GitError('git_unavailable', '未找到 Git，请先安装 Git 并加入 PATH。')
        if read_only and arguments and arguments[0] in {'status', 'diff', 'log', 'show'}:
            try:
                env = await asyncio.to_thread(inspection_environment, work_dir=root, git=self.executable)
            except OSError as exc:
                raise GitError('git_filter_error', str(exc)) from exc
        else:
            env = inspection_environment() if read_only else config_environment()
        # Config file routing is legitimate user configuration (and is how
        # isolated tests avoid the machine's identity); only command injections
        # such as GIT_CONFIG_COUNT/PARAMETERS are stripped for mutations.
        if not read_only:
            for key in ('GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_NOSYSTEM'):
                if key in os.environ:
                    env[key] = os.environ[key]
        env.update(GCM_INTERACTIVE='Never', GIT_OPTIONAL_LOCKS='0' if read_only else '1')
        # An inherited protocol allowlist can override command-line file restrictions.
        if arguments[:2] == ('-c', 'protocol.file.allow=never'):
            env.pop('GIT_ALLOW_PROTOCOL', None)
        env.setdefault('GIT_SSH_COMMAND', 'ssh -o BatchMode=yes -o StrictHostKeyChecking=yes')
        argv = [self.executable, '--no-pager']
        if literal_pathspecs:
            argv.append('--literal-pathspecs')
        argv += ['-c', 'color.ui=false', '-c', 'core.quotepath=false', '-c', 'protocol.ext.allow=never']
        if not read_only:
            extra_cfg: list[str] = []
            if arguments:
                verb = _extract_git_verb(arguments)
                if verb in {'fetch', 'pull', 'push', 'ls-remote', 'clone'}:
                    probe = await self.call(root, 'config', '--null', '--list', read_only=True, limit=262144)
                    if probe.timed_out or probe.exit_code != 0 or probe.stdout_truncated:
                        raise GitError('git_unsafe_remote', '无法完整核验 Git 远端配置，已拒绝执行以防任意命令执行。')
                    for entry in _decode(probe.stdout).split('\0'):
                        if not entry:
                            continue
                        key, _, value = entry.partition('\n')
                        k_low = key.casefold()
                        val = value.strip()
                        if k_low.startswith('remote.') and k_low.endswith('.uploadpack') and val and val != 'git-upload-pack':
                            raise GitError('git_unsafe_remote', f'检测到自定义 {key}，已拒绝执行以防任意命令执行。')
                        if k_low.startswith('remote.') and k_low.endswith('.receivepack') and val and val != 'git-receive-pack':
                            raise GitError('git_unsafe_remote', f'检测到自定义 {key}，已拒绝执行以防任意命令执行。')
                    # Inspect repo-local credential.helper / credential.*.helper (only when inside a repo).
                    local_probe = await self.call(root, 'config', '--local', '--null', '--list', read_only=True, limit=262144)
                    local_bare = 'protocol.file.allow=user' in arguments
                    if local_probe.timed_out or local_probe.stdout_truncated:
                        raise GitError('git_unsafe_remote', '无法完整核验本地 Git 凭据配置，已拒绝执行。')
                    if local_probe.exit_code == 0 and local_probe.stdout:
                        for entry in _decode(local_probe.stdout).split('\0'):
                            if not entry:
                                continue
                            key, _, value = entry.partition('\n')
                            k_low = key.casefold()
                            val = value.strip()
                            if (k_low == 'credential.helper' or (k_low.startswith('credential.') and k_low.endswith('.helper'))) and val:
                                if not local_bare:
                                    raise GitError('git_unsafe_remote', f'检测到仓库本地自定义 {key}，已拒绝执行以防任意命令执行。')
                                extra_cfg += ['-c', f'{key}=']
                if verb in {'add', 'restore', 'rm', 'commit', 'switch', 'checkout', 'merge', 'pull', 'clone', 'reset'}:
                    if (root / '.git').exists():
                        try:
                            filter_pairs = await asyncio.to_thread(_filter_overrides, root, env, self.executable)
                        except OSError as exc:
                            raise GitError('git_filter_error', str(exc)) from exc
                        for fkey, fval in filter_pairs:
                            extra_cfg += ['-c', f'{fkey}={fval}']
            argv += ['-c', 'core.fsmonitor=false', '-c', 'diff.external=', *extra_cfg]
            if not allow_hooks:
                argv += ['-c', f'core.hooksPath={os.devnull}']
        argv += ['-C', str(root), *arguments]
        return await run_process(
            argv=argv,
            cwd=str(root), env=env, stdin=stdin, timeout=timeout, output_limit=limit,
        )

    async def text(self, root: Path, *arguments: str, **options: Any) -> str:
        result = await self.call(root, *arguments, **options)
        if result.timed_out:
            raise GitError('timeout', 'Git 执行超时，请先核对实际仓库状态再重试。')
        if result.exit_code != 0:
            raise GitError('git_error', _redact(_decode(result.stderr) or _decode(result.stdout)))
        if result.stdout_truncated:
            raise GitError('git_output_limit', 'Git 输出超过限制，请缩小路径或历史范围。')
        return _decode(result.stdout)

    def target(self, value: str) -> Path:
        path = Path(value).expanduser()
        path = (path if path.is_absolute() else self.cwd / path).resolve()
        if not self.sandbox.contains(path):
            raise SandboxViolation('仓库目录超出项目或受信任目录')
        return path

    async def root(self, value: str) -> Path:
        requested = self.target(value)
        if not requested.is_dir():
            raise GitError('not_a_repository', '仓库目录不存在。')
        probe = await self.call(requested, 'rev-parse', '--show-toplevel')
        if probe.timed_out:
            raise GitError('timeout', '读取仓库信息超时。')
        if probe.exit_code != 0:
            raise GitError('not_a_repository', '当前目录不是 Git 工作仓库；可使用 git_init 或 git_clone。')
        root = Path(_decode(probe.stdout).strip()).resolve()
        if not self.sandbox.contains(root):
            raise SandboxViolation('检测到仓库根目录在项目外；请直接打开该仓库或加入受信任目录。')
        return root

    def _exclude_internal_paths(self, root: Path) -> None:
        """把应用自己的目录写进 `.git/info/exclude`。

        只写本地排除（不碰用户的 `.gitignore`，也不会被提交），这样终端里
        `git status` 和面板看到的是同一件事；失败不影响初始化本身。
        """
        git_dir = root / '.git'
        exclude = git_dir / 'info' / 'exclude'
        try:
            if is_link(git_dir) or is_link(exclude.parent) or is_link(exclude):
                return
            existing = exclude.read_text(encoding='utf-8') if exclude.exists() else ''
            missing = [value for value in INTERNAL_PATHS if value not in existing]
            if not missing:
                return
            exclude.parent.mkdir(parents=True, exist_ok=True)
            if is_link(exclude.parent) or is_link(exclude):
                return
            prefix = '' if not existing or existing.endswith('\n') else '\n'
            exclude.write_text(existing + prefix + ''.join(value + '\n' for value in missing),
                               encoding='utf-8')
        except OSError:
            return

    def paths(self, root: Path, values: list[str]) -> list[str]:
        result = []
        for value in values:
            candidate = Path(value)
            if candidate.is_absolute() or re.match(r'^[A-Za-z]:', value):
                raise ValueError('文件路径必须相对仓库根目录')
            full = (root / candidate).resolve()
            if (not full.is_relative_to(root) or not self.sandbox.contains(full)
                    or any(_clean_path_segment(part) == '.git' for part in candidate.parts)
                    or any(_clean_path_segment(part) == '.git' for part in full.relative_to(root).parts)):
                raise SandboxViolation('文件路径超出仓库或指向 Git 内部目录')
            result.append(full.relative_to(root).as_posix() or '.')
        return result

    async def status(self, root: Path, *, untracked: bool = True, review: bool = False) -> dict[str, Any]:
        untracked_flag = '--untracked-files=all' if untracked else '--untracked-files=no'
        try:
            raw = await self.text(root, 'status', '--porcelain=v2', '-z', '--branch', untracked_flag, limit=4*1024*1024)
        except GitError:
            fallback = '--untracked-files=normal' if untracked else '--untracked-files=no'
            raw = await self.text(root, 'status', '--porcelain=v2', '-z', '--branch', fallback, limit=4*1024*1024)
        records = iter(raw.split('\0'))
        staged, working = [], []
        payload: dict[str, Any] = {'root': str(root), 'branch': '', 'head': '', 'upstream': '',
                                   'ahead': 0, 'behind': 0, 'files': [], 'staged_count': 0,
                                   'unstaged_count': 0, 'conflict_count': 0, 'untracked_count': 0,
                                   'omitted_files': 0, 'clean': True}
        used = 0
        for record in records:
            if record.startswith('# branch.'):
                key, value = record[9:].split(' ', 1)
                if key == 'head':
                    payload['branch'] = value
                elif key == 'oid':
                    payload['head'] = '' if value == '(initial)' else value
                elif key == 'upstream':
                    payload['upstream'] = value
                elif key == 'ab':
                    ahead, behind = value.split()
                    payload.update(ahead=int(ahead[1:]), behind=int(behind[1:]))
                continue
            if not record:
                continue
            original = None
            if record.startswith('? '):
                index, worktree, name = '?', '?', record[2:]
                if is_internal_path(name):
                    # `.codepulse/` 是应用自己的会话与备份数据，不属于项目内容：
                    # 列进「文件变更」既看不懂，也容易被一起提交上去。
                    continue
                payload['untracked_count'] += 1
            elif record.startswith(('1 ', '2 ', 'u ')):
                parts = record.split(' ', {'1': 8, '2': 9, 'u': 10}[record[0]])
                index, worktree = parts[1]
                name = parts[-1]
                if record[0] == '2':
                    original = next(records)
                if is_internal_path(name) and index == '.':
                    continue
                payload['staged_count'] += index != '.'
                payload['unstaged_count'] += worktree != '.'
                payload['conflict_count'] += record[0] == 'u'
            else:
                continue
            if review:
                if index not in ('.', '?'):
                    # Include the index object id and mode, independent of working tree edits.
                    staged.append((index, name, original, parts[3], parts[4], parts[6], parts[7]))
                if worktree != '.':
                    try:
                        st = (root / name).lstat()
                        stamp = (st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns)
                    except FileNotFoundError:
                        stamp = None
                    working.append((name, worktree, stamp))
            payload['clean'] = False
            row = {'path': name, 'index': index, 'worktree': worktree, 'original_path': original}
            size = len(json.dumps(row, ensure_ascii=False))
            if len(payload['files']) < 200 and used + size < 100000:
                payload['files'].append(row)
                used += size
            else:
                payload['omitted_files'] += 1
        if review:
            payload['review'] = ((str(root), payload['branch'], payload['head']), tuple(staged), tuple(working))
        return payload

    async def branch_name(self, root: Path, name: str) -> None:
        result = await self.call(root, 'check-ref-format', '--branch', name)
        if result.exit_code or name.startswith('@{-'):
            raise ValueError('分支名称无效')

    async def discard(self, value: str) -> dict[str, Any]:
        """Remove the metadata of a repository that has no commits yet.

        The counterpart of a mistaken `git init`: while HEAD is unborn there is
        no history, stash or remote-tracking data to lose, so only the `.git`
        skeleton created by init disappears. Anything with history is refused.
        """
        if self.sandbox.root_only:
            raise GitError('worktree_boundary', '隔离 Worktree 不允许删除 Git 元数据。')
        requested = self.target(value)
        if not requested.is_dir():
            raise GitError('not_a_repository', '目录不存在。')
        git_dir = requested / '.git'
        if is_link(git_dir):
            raise GitError('git_unsafe_metadata', '.git 是链接或重解析点，未删除任何内容。')
        original = git_dir.lstat() if git_dir.is_dir() else None
        probe = await self.call(requested, 'rev-parse', '--show-toplevel')
        if probe.exit_code != 0:
            raise GitError('not_a_repository', '当前目录不是 Git 工作仓库。')
        root = Path(_decode(probe.stdout).strip()).resolve()
        if root != requested:
            raise GitError('git_nested_repository', '当前目录位于另一个仓库内部，未删除任何内容。')
        head = await self.call(root, 'rev-parse', '--verify', '--quiet', 'HEAD')
        if head.timed_out:
            raise GitError('timeout', '检查仓库历史超时，未删除任何内容。')
        if head.exit_code == 0:
            raise GitError('git_has_commits', '仓库已有提交，不能撤销初始化；请改用删除分支或新建仓库。')
        if head.exit_code != 1:
            raise GitError('git_error', '无法核实仓库历史状态，未删除任何内容。')
        for command in (('stash', 'list'), ('for-each-ref', 'refs/heads', 'refs/remotes', 'refs/tags')):
            check = await self.call(root, *command)
            if check.timed_out:
                raise GitError('timeout', '检查仓库引用超时，未删除任何内容。')
            if check.exit_code != 0:
                raise GitError('git_error', '无法核实仓库引用状态，未删除任何内容。')
            if _decode(check.stdout).strip():
                raise GitError('git_has_refs', '仓库里还有引用，未删除任何内容。')
        if original is None or not git_dir.is_dir():
            raise GitError('not_a_repository', '未找到 .git 目录。')
        if is_link(git_dir) or not os.path.samestat(original, git_dir.lstat()):
            raise GitError('git_unsafe_metadata', '检查期间 .git 发生变化，未删除任何内容。')
        # 先改名再删：改名是原子的，删除中途失败还能原样改回来。
        retired = root / f'.git.codepulse-undo-{int(time.time())}'
        git_dir.rename(retired)
        try:
            if is_link(retired) or not os.path.samestat(original, retired.lstat()):
                raise OSError('检查期间 .git 发生变化')
            _remove_tree(retired)
        except OSError as exc:
            try:
                retired.rename(git_dir)
            except OSError as restore_exc:
                raise GitError('git_undo_failed', f'删除 .git 失败且未能恢复原目录（残留 {retired.name}）：{exc}；{restore_exc}') from exc
            raise GitError('git_undo_failed', f'删除 .git 中途失败，已尝试恢复原目录：{exc}') from exc
        return {'operation': 'git_discard', 'exit_code': 0, 'timed_out': False, 'stderr': '',
                'stdout': f'已删除 {git_dir}', 'removed': str(git_dir)}

    async def _remote_options(self, root: Path, url: str) -> list[str]:
        """Validate the destination Git will use, before allowing any transport."""
        effective = await self.text(root, 'ls-remote', '--get-url', '--', url, limit=8192)
        if effective.rstrip('\r\n') != url:
            raise GitError('git_unsafe_remote', 'Git 配置改写了远端地址，请使用实际的公网地址。')
        return await self._network_options([url])

    async def _network_options(self, urls: list[str]) -> list[str]:
        options = ['-c', 'protocol.file.allow=never', '-c', 'protocol.allow=never',
                   '-c', 'http.followRedirects=false', '-c', 'http.proxy=', '-c', 'http.curloptResolve=']
        try:
            targets = dict.fromkeys(remote_target(url) for url in urls)
            if not targets:
                raise ValueError('远端地址为空')
            for scheme, host, port in targets:
                authority = f'[{host}]' if ':' in host else host
                _, address = await asyncio.wait_for(
                    public_target_async(f'https://{authority}:{port}/', allow_custom_ports=True), 8,
                )
                options += ['-c', f'protocol.{scheme}.allow=always']
                if scheme in {'https', 'http'} and host != address and ':' not in host:
                    target = f'[{address}]' if ':' in address else address
                    options += ['-c', f'http.curloptResolve={host}:{port}:{target}']
        except (ValueError, OSError, asyncio.TimeoutError) as exc:
            raise GitError('git_unsafe_remote', '无法确认 Git 远端为公网地址，已取消操作。') from exc
        return options

    async def _configured_remote_options(self, root: Path, remote: str, *, push: bool) -> list[str]:
        # Push URLs may be distinct from the fetch URL and may have multiple targets.
        flags = ['--push', '--all'] if push else []
        raw = await self.text(root, 'remote', 'get-url', *flags, '--', remote, limit=8192)
        urls = raw.splitlines()
        # Check custom uploadpack/receivepack helpers (Git gives .git/config
        # precedence over `-c remote.<name>.uploadpack=...`). Fail closed on
        # timeout, non-zero exit, or truncation so oversized configs cannot bypass it.
        cfg_probe = await self.call(root, 'config', '--null', '--list', read_only=True, limit=262144)
        if cfg_probe.timed_out or cfg_probe.exit_code != 0 or cfg_probe.stdout_truncated:
            raise GitError('git_unsafe_remote', f'无法完整核验远端 {remote} 的 Git 配置（超时、失败或超出大小上限），已拒绝执行。')
        if cfg_probe.stdout:
            upload_key = f'remote.{remote}.uploadpack'.casefold()
            receive_key = f'remote.{remote}.receivepack'.casefold()
            for entry in _decode(cfg_probe.stdout).split('\0'):
                if not entry:
                    continue
                key, _, value = entry.partition('\n')
                k_low = key.casefold()
                val = value.strip()
                if k_low == upload_key and val and val != 'git-upload-pack':
                    raise GitError('git_unsafe_remote', f'远端 {remote} 配置了自定义 uploadpack，已拒绝执行以防任意命令执行。')
                if k_low == receive_key and val and val != 'git-receive-pack':
                    raise GitError('git_unsafe_remote', f'远端 {remote} 配置了自定义 receivepack，已拒绝执行以防任意命令执行。')
        # Keep existing project-local bare remotes usable without enabling local
        # paths for clone / remote add or mixing file and network destinations.
        if len(urls) == 1 and not urls[0].replace('\\', '/').startswith('//'):
            path = Path(urls[0])
            if path.is_absolute() and path.is_relative_to(self.sandbox.root):
                try:
                    repo = plain_child(self.sandbox.root, path.relative_to(self.sandbox.root))
                    if (plain_child(repo, Path('HEAD')).is_file() and plain_child(repo, Path('objects')).is_dir()
                            and not plain_child(repo, Path('objects/info/alternates')).exists()):
                        return [
                            '-c', 'protocol.allow=never',
                            '-c', 'protocol.file.allow=user',
                        ]
                except (ValueError, OSError, RuntimeError):
                    pass
        return await self._network_options(urls)

    async def execute(self, name: str, args: dict[str, Any], *, expected_ref=None) -> dict[str, Any]:
        boundary = self.sandbox.worktree_execution_error(name)
        if boundary:
            raise GitError('worktree_boundary', boundary)
        validate_git(name, args)
        if name in {'git_init', 'git_clone'}:
            target = self.target(args.get('path', '.'))
            if name == 'git_clone':
                if target.exists() and (not target.is_dir() or any(target.iterdir())):
                    raise GitError('file_exists', '克隆目标非空，命令尚未执行。')
                target.parent.mkdir(parents=True, exist_ok=True)
                options = await self._remote_options(target.parent, args['url'])
                command = ['clone', '--', args['url'], str(target)]
                if args.get('branch'):
                    command[1:1] = ['--branch', args['branch']]
                output = await self.text(target.parent, *options, *command, read_only=False, allow_hooks=False, timeout=180)
            else:
                target.mkdir(parents=True, exist_ok=True)
                if (target / '.git').exists():
                    raise GitError('file_exists', '目标已是仓库，未重新初始化。')
                await self.branch_name(target, args.get('branch', 'main'))
                output = await self.text(target, 'init', '--initial-branch=' + args.get('branch', 'main'), read_only=False)
                self._exclude_internal_paths(target)
            return {'operation': name, 'stdout': output, 'exit_code': 0, 'status': await self.status(target)}
        root = await self.root(args.get('path', '.'))
        # Agent mutations and desktop requests are serialized by their caller;
        # Git's own index/ref locks arbitrate other clients and processes.
        return await self._execute(root, name, args, expected_ref=expected_ref)

    async def _execute(self, root: Path, name: str, args: dict[str, Any], *, expected_ref=None) -> dict[str, Any]:
        paths = self.paths(root, args.get('paths', []))
        if name == 'git_status':
            return await self.status(root)
        if name == 'git_diff':
            if any(secret_file_name(rel) is not None for rel in paths):
                raise SandboxViolation('内置规则：禁止通过 git_diff 读取凭据文件差异')
            command = ['diff', '--no-ext-diff', '--no-textconv', '--no-color']
            if args.get('staged'):
                command.append('--cached')
            if args.get('ref'):
                command += ['--end-of-options', args['ref']]
            if paths and '.' not in paths:
                result = await self.call(root, *command, '--', *paths, limit=30000)
            else:
                targets = paths or ['.']
                result = await self.call(root, *command, '--', *targets, *_SECRET_DIFF_EXCLUDES,
                                         limit=30000, literal_pathspecs=False)
            payload = self.output(result, staged=args.get('staged', False))
            payload['patch'] = _filter_secret_diff_sections(payload.pop('stdout'))
            return payload
        if name == 'git_log':
            if any(secret_file_name(rel) is not None for rel in paths):
                raise SandboxViolation('内置规则：禁止通过 git_log 查询凭据文件历史')
            state = await self.status(root, untracked=False)
            if not state['head']:
                return {'commits': [], 'unborn': True}
            raw = await self.text(root, 'log', '--no-show-signature', '-n', str(args.get('limit', 20)),
                                  '--format=%H%x00%an%x00%aI%x00%s%x00', '--end-of-options',
                                  args.get('ref', 'HEAD'), '--', *paths)
            values = raw.rstrip('\n').split('\0')
            return {'root': str(root), 'commits': [{'hash': values[i].strip(), 'author': values[i+1], 'date': values[i+2],
                                 'subject': values[i+3]} for i in range(0, len(values)-1, 4)]}
        if name == 'git_branches':
            raw = await self.text(root, 'for-each-ref', '--format=%(refname:short)%00%(objectname)%00%(upstream:short)%00%(HEAD)%00%(refname)',
                                  'refs/heads', 'refs/remotes')
            branches = []
            for line in raw.splitlines():
                fields = line.split('\0')
                local = fields[4].startswith('refs/heads/')
                branch = {**dict(zip(('name', 'hash', 'upstream', 'current'), fields[:4])), 'local': local}
                if local:
                    branch['name'] = fields[4][len('refs/heads/'):]
                branches.append(branch)
            return {'branches': branches}
        if name == 'git_remotes':
            raw = await self.text(root, 'remote', '-v')
            return {'remotes': _redact(raw)}
        state = (await self.status(root) if name in {'git_unstage', 'git_commit', 'git_switch', 'git_pull', 'git_push'} else {})
        if name in {'git_switch', 'git_pull'} and (state['staged_count'] or state['unstaged_count'] or state['conflict_count']):
            raise GitError('git_dirty_worktree', '存在已跟踪文件的未提交修改或冲突；先提交或处理修改后再操作。')
        command: list[str]
        stdin = None
        if name == 'git_stage':
            self._exclude_internal_paths(root)
            command = ['add', '--', *paths]
        elif name == 'git_unstage':
            command = (['restore', '--staged', '--', *paths] if state['head'] else
                       ['rm', '--cached', '-r', '-f', '--ignore-unmatch', '--', *paths])
        elif name == 'git_commit':
            if expected_ref is not None and expected_ref != (str(root), state['branch'], state['head']):
                raise GitError('git_changed', '提交目标已变化，请重新核对暂存区。')
            if not state['staged_count']:
                raise GitError('git_nothing_staged', '暂存区为空；请先查看差异并暂存要提交的明确文件。')
            if state['conflict_count']:
                raise GitError('git_conflict', '仍有未解决冲突，未创建提交。')
            command, stdin = ['commit', '--file=-', '--cleanup=verbatim'], args['message'].encode('utf-8')
        elif name in {'git_branch', 'git_switch'}:
            await self.branch_name(root, args['name'])
            if name == 'git_switch':
                command = ['switch', '--', args['name']]
            elif args['action'] == 'create':
                command = ['branch', '--', args['name'], args.get('start_point', 'HEAD')]
            else:
                command = ['branch', '-d', '--', args['name']]
        elif name == 'git_remote':
            if not re.fullmatch(r'[\w.-]+', args['name']):
                raise ValueError('远端名称只能包含字母、数字、下划线、点和连字符')
            command = ['remote', args['action'], args['name']]
            if args['action'] == 'add':
                await self._remote_options(root, args['url'])
                command.append(args['url'])
        else:
            remote = args.get('remote', 'origin')
            remotes = (await self.text(root, 'remote')).splitlines()
            if remote not in remotes:
                raise GitError('git_remote_missing', f'远端 {remote} 不存在；先用 git_remotes 查看或 git_remote 添加。')
            if name == 'git_fetch':
                command = ['fetch', '--', remote]
                if args.get('branch'):
                    await self.branch_name(root, args['branch'])
                    command.append(args['branch'])
            else:
                branch = args.get('branch') or state['branch']
                if not branch or branch in {'HEAD', '(detached)'}:
                    raise GitError('git_detached_head', '当前处于 Detached HEAD 状态，请先切换到分支或显式指定 branch。')
                await self.branch_name(root, branch)
                if name == 'git_pull':
                    command = ['pull', '--ff-only', '--no-rebase', '--no-autostash', '--', remote, branch]
                else:
                    destination = args.get('remote_branch', branch)
                    await self.branch_name(root, destination)
                    command = ['-c', 'push.followTags=false', '-c', 'push.recurseSubmodules=no',
                               'push', '--porcelain', '--no-force']
                    if args.get('set_upstream'):
                        command.append('--set-upstream')
                    command += ['--', remote, f'refs/heads/{branch}:refs/heads/{destination}']
            options = await self._configured_remote_options(root, remote, push=name == 'git_push')
            if 'protocol.file.allow=user' in options:
                if name == 'git_fetch':
                    command = ['fetch', '--upload-pack=git-upload-pack', *command[1:]]
                elif name == 'git_pull':
                    command = ['pull', '--upload-pack=git-upload-pack', *command[1:]]
                else:
                    push_idx = command.index('push')
                    command = [*command[:push_idx + 1], '--receive-pack=git-receive-pack', *command[push_idx + 1:]]
            command = [*options, '-c', 'fetch.recurseSubmodules=false', *command]
        allow_hooks = (
            name not in {'git_fetch', 'git_pull', 'git_push'}
            and not self.sandbox.root_only
            and os.getenv('CODEPULSE_WORKTREE_HOOKS', '').strip().lower() == 'inherit'
        )
        result = await self.call(root, *command, read_only=False, stdin=stdin, allow_hooks=allow_hooks,
                                 timeout=180 if name in {'git_fetch', 'git_pull', 'git_push'} else 60,
                                 limit=20000)
        payload = self.output(result, operation=name)
        try:
            payload['status'] = await self.status(root)
        except GitError as exc:
            payload['status_error'] = str(exc)
        if name == 'git_commit' and result.exit_code == 0 and not result.timed_out:
            payload['commit'] = (payload.get('status') or {}).get('head', '')
        return payload

    async def amend_commit(self, root: Path, message: str, *, expected_ref=None) -> dict[str, Any]:
        """Amend the current HEAD commit with optional already-staged changes."""
        if self.sandbox.root_only:
            raise GitError('worktree_boundary', '隔离 Worktree 不允许改写提交。')
        if not isinstance(message, str) or not message.strip() or '\0' in message:
            raise ValueError('提交说明必须为非空字符串且不包含空字符')
        state = await self.status(root)
        if expected_ref is not None and expected_ref != (str(root), state['branch'], state['head']):
            raise GitError('git_changed', '追加目标已变化，请重新查看提交。')
        if not state['head']:
            raise GitError('git_no_head', '当前分支尚无提交记录，无法追加提交。')
        if state['conflict_count']:
            raise GitError('git_conflict', '仍有未解决冲突，无法追加提交。')
        allow_hooks = (
            not self.sandbox.root_only
            and os.getenv('CODEPULSE_WORKTREE_HOOKS', '').strip().lower() == 'inherit'
        )
        result = await self.call(
            root,
            'commit', '--amend', '--file=-', '--cleanup=verbatim',
            read_only=False,
            allow_hooks=allow_hooks,
            stdin=message.encode('utf-8'),
            timeout=60,
            limit=20000,
        )
        payload = self.output(result, operation='git_commit_amend')
        try:
            payload['status'] = await self.status(root)
        except GitError as exc:
            payload['status_error'] = str(exc)
        if result.exit_code == 0 and not result.timed_out:
            payload['commit'] = (payload.get('status') or {}).get('head', '')
        return payload

    async def inspect_commit_actions(
        self, *, snapshot: tuple[Path, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Inspect repository HEAD, upstream ahead count, and remotes for amend/push availability."""
        empty = {
            'is_repo': False,
            'has_head': False,
            'branch': '',
            'upstream': '',
            'ahead': 0,
            'behind': 0,
            'remote': '',
            'can_amend': False,
            'can_push': False,
            'push_subtitle': '没有可推送的提交',
            'set_upstream': False,
        }
        if snapshot is None:
            try:
                repo = await self.root('.')
            except (GitError, SandboxViolation):
                return empty
            state = await self.status(repo, untracked=False)
        else:
            repo, state = snapshot
        has_head = bool(state.get('head'))
        branch = str(state.get('branch') or '')
        upstream = str(state.get('upstream') or '')
        ahead = int(state.get('ahead') or 0)
        behind = int(state.get('behind') or 0)
        can_amend = has_head
        if not has_head:
            return {
                **empty,
                'is_repo': True,
                'branch': branch,
            }
        if upstream:
            remote = upstream.split('/', 1)[0]
            can_push = ahead > 0
            push_subtitle = f'推送 {ahead} 个提交到 {upstream}' if can_push else '没有可推送的提交'
            return {
                'is_repo': True,
                'has_head': True,
                'branch': branch,
                'upstream': upstream,
                'ahead': ahead,
                'behind': behind,
                'remote': remote,
                'can_amend': can_amend,
                'can_push': can_push,
                'push_subtitle': push_subtitle,
                'set_upstream': False,
            }
        remotes = [r.strip() for r in (await self.text(repo, 'remote')).splitlines() if r.strip()]
        default_remote = 'origin' if 'origin' in remotes else (remotes[0] if remotes else '')
        can_push = bool(default_remote and branch and branch not in {'HEAD', '(detached)'})
        push_subtitle = f'推送分支 {branch} 到 {default_remote}' if can_push else '没有可推送的提交'
        return {
            'is_repo': True,
            'has_head': True,
            'branch': branch,
            'upstream': '',
            'ahead': ahead,
            'behind': behind,
            'remote': default_remote,
            'can_amend': can_amend,
            'can_push': can_push,
            'push_subtitle': push_subtitle,
            'set_upstream': can_push,
        }

    @staticmethod
    def output(result: Any, **extra: Any) -> dict[str, Any]:
        return {'exit_code': result.exit_code, 'stdout': _redact(_decode(result.stdout)),
                'stderr': _redact(_decode(result.stderr)), 'timed_out': result.timed_out,
                'output_complete': result.output_complete,
                'output_truncated': result.stdout_truncated or result.stderr_truncated,
                'cleanup_complete': result.cleanup_complete, **extra}


async def execute_git(name: str, args: dict[str, Any], cwd: str | Path, sandbox: PathSandbox) -> dict[str, Any]:
    return await GitRepository(cwd, sandbox).execute(name, args)
