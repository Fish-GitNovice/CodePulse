"""Check release archives contain application assets and no local runtime data."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import sys
import tarfile
import zipfile


def check(directory: Path) -> None:
    sources = list(directory.glob('*.tar.gz'))
    wheels = list(directory.glob('*.whl'))
    if len(sources) != 1 or len(wheels) != 1:
        raise ValueError('Expected exactly one source archive and one wheel')
    with tarfile.open(sources[0]) as archive:
        names = {PurePosixPath(*PurePosixPath(item.name).parts[1:]).as_posix()
                 for item in archive.getmembers() if item.isfile()}
    runtime_modules = {
        'codepulse/agent/iteration_request.py', 'codepulse/agent/stream_retry.py',
        'codepulse/agent/tool_markup.py',
        'codepulse/agent/decision_evidence.py', 'codepulse/config_secrets.py',
        'codepulse/desktop/chat/desktop_batches.py', 'codepulse/observability.py',
        'codepulse/runtime_logging.py', 'codepulse/server/_winpty_host.py',
        'codepulse/turn_presentation.py', 'codepulse/user_scope.py',
        'codepulse/quota_feature.py',
        'codepulse/provider_quota.py',
        'codepulse/provider_quota_cookie.py',
        'codepulse/desktop/plugins/builtin_quota.py',
        'codepulse/desktop/settings/desktop_quota_login.py',
        'codepulse/desktop/settings/quota_picker.py',
    }
    required = {'pyproject.toml', 'uv.lock', 'src/codepulse/cli.py', 'tests/conftest.py',
                'evals/selftest.py', 'evals/harness/runner.py', 'evals/harness/tasks.py',
                'evals/blind_eval/__init__.py', 'evals/ux_quality/__init__.py',
                'evals/user_simulation/__init__.py',
                'evals/harness/verdict.py', 'packaging/codepulse.spec', 'scripts/check_distributions.py',
                'packaging/hooks/hook-PySide6.QtQml.py', 'packaging/hooks/hook-sqlalchemy.py'}
    required.update(f'src/{module}' for module in runtime_modules)
    if missing := required - names:
        raise ValueError(f'Source archive is missing: {sorted(missing)}')
    forbidden = {'output', '.codepulse', '__pycache__', '.venv', '.selftest', '.compare', '.recheck-config'}
    for name in names:
        path = PurePosixPath(name)
        if (forbidden.intersection(path.parts) or path.suffix in {'.pyc', '.sqlite3', '.dpapi'}
                or path.name in {'.env', '.dev_secret_key'}):
            raise ValueError(f'Runtime data in source archive: {name}')
    with zipfile.ZipFile(wheels[0]) as archive:
        packaged = set(archive.namelist())
    assets = {'codepulse/assets/fonts/Inter-Variable.ttf',
              'codepulse/assets/fonts/Inter-Italic-Variable.ttf',
              'codepulse/assets/fonts/Inter-OFL.txt',
              'codepulse/assets/fonts/GoogleSansCode-Variable.ttf',
              'codepulse/assets/fonts/GoogleSansCode-OFL.txt',
              'codepulse/prompt/text/tools.json',
              'codepulse/skills/builtin/commit/SKILL.md',
              'codepulse/subagent/builtin/explore.md',
              'codepulse/desktop/settings/web/shell.html',
              'codepulse/desktop/settings/web/styles.css',
              'codepulse/desktop/settings/web/01_state_bridge.js',
              'codepulse/desktop/settings/web/07_search_theme_init.js'}
    if missing := (assets | runtime_modules) - packaged:
        raise ValueError(f'Wheel is missing assets: {sorted(missing)}')
    print(f'Distributions verified: {len(names)} source files, {len(packaged)} wheel entries; '
          f'sdist {sources[0].stat().st_size / 1024**2:.1f} MiB')


if __name__ == '__main__':
    check(Path(sys.argv[1] if len(sys.argv) > 1 else 'dist'))
