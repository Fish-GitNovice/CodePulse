"""子进程能看到什么环境变量：运行时变量照给，凭据一律不给。

宿主进程的环境里混着两类东西：

* **运行时**：``PATH`` / ``TEMP`` / ``COMSPEC`` / 编码与代理设置。Node 与
  Python 启动器没有它们就跑不起来，必须保留。
* **凭据**：``*_API_KEY`` / ``*_TOKEN`` / ``AWS_ACCESS_KEY_ID`` / ``DATABASE_URL``。
  子进程没有理由读到它们——第三方 MCP server、项目 Hook 脚本、Skill 工具脚本
  都是"别人的代码"，一旦继承就是静默外带（连日志都不用留）。

所以分两档：

- :func:`runtime_environment` 白名单，给可执行的第三方代码（MCP / Hook / Skill）；
- :func:`filtered_environment` 全继承但剔除凭据，给 ``run`` 这类用户直接
  批准的命令——它们常常要读代理、npm 配置、工具链目录，砍太狠会把正常开发
  流程弄坏，但密钥仍然不该出现在里面。

两档都留了同一处出口：调用方显式传入的 ``env`` 字段永远覆盖结果，确认框会
把这份覆盖展示给用户。
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

# 配置里 ``${VAR}`` 的写法。放在这里而不是 `config.py`：配置展开与子进程
# 环境过滤必须认同一套语法，否则"配置里写了要用的 key"会被过滤掉。
ENV_REF_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

# 启动器、临时目录、编码、代理、工具链定位——子进程缺了就跑不起来的东西。
RUNTIME_KEYS = frozenset({
    "PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR",
    "TEMP", "TMP", "TMPDIR", "HOME", "HOMEDRIVE", "HOMEPATH", "USERPROFILE",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
    "COMMONPROGRAMW6432", "ALLUSERSPROFILE", "PUBLIC", "PSMODULEPATH",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "OS",
    "USERNAME", "USERDOMAIN", "USER", "LOGNAME", "SHELL", "TERM",
    "LANG", "LANGUAGE", "TZ",
    "PYTHONUTF8", "PYTHONIOENCODING", "PYTHONUNBUFFERED", "PYTHONHOME", "PYTHONPATH",
    "VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV", "NODE_PATH",
    "JAVA_HOME", "MAVEN_HOME", "GRADLE_HOME", "GOROOT", "GOPATH",
    "CARGO_HOME", "RUSTUP_HOME", "DOTNET_ROOT", "DOTNET_CLI_TELEMETRY_OPTOUT",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    # 桌面会话定位：wl-paste / xclip / LibreOffice 靠它连上当前会话。
    # 这些是"我在哪个显示器上"，不是凭据。
    "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "XDG_SESSION_TYPE",
    "DBUS_SESSION_BUS_ADDRESS",
})
# 前缀白名单要写得比键名表短：npm/yarn 的配置项是一个家族。
RUNTIME_PREFIXES = ("NPM_CONFIG_", "YARN_", "LC_", "PYTHON", "MINGW", "MSYS", "CONDA_",
                    "XDG_")

# 名字本身就说明是凭据的，精确匹配（不能按前缀砍：AWS_REGION 也是 AWS_）。
CREDENTIAL_NAMES = frozenset({
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN", "AWS_BEARER_TOKEN_BEDROCK",
    "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_API_KEY", "GCLOUD_API_KEY",
    "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT", "GITLAB_TOKEN", "GITLAB_PAT",
    "NPM_TOKEN", "PYPI_TOKEN", "_AUTHTOKEN", "YARN_NPM_AUTH_IDENT",
    "PRIVATE_KEY", "CLIENT_SECRET", "GOOGLE_APPLICATION_CREDENTIALS_JSON",
    "TWINE_PASSWORD", "DOCKER_AUTH_CONFIG", "PGPASSWORD", "PGPASSFILE",
    "MYSQL_PWD", "SSH_AUTH_SOCK", "GIT_ASKPASS", "NETRC",
    "ANSIBLE_VAULT_PASSWORD", "DATABASE_URL", "DB_URL", "REDIS_URL",
    "POSTGRES_URL", "POSTGRESQL_URL", "MYSQL_URL", "MARIADB_URL",
    "MONGODB_URL", "MONGO_URL", "AMQP_URL", "RABBITMQ_URL", "KAFKA_URL",
    "REDIS_TLS_URL", "CLICKHOUSE_URL", "ELASTICSEARCH_URL",
    "KUBECONFIG", "DOCKER_CONFIG",
    "SENTRY_AUTH_TOKEN",
    # 裸名：用户/供应商把变量就叫这个（2026-11-17 审计 H-3 实测漏判）。
    "TOKEN", "ACCESS_TOKEN", "AUTH_TOKEN", "REFRESH_TOKEN",
    "PASSWORD", "PASSWD", "SECRET", "API_KEY", "APIKEY",
    "CREDENTIALS", "CREDENTIAL",
})
# 后缀族：OPENAI_API_KEY、HF_TOKEN、DASHSCOPE_API_KEY 都被这几条覆盖。
# `_KEY` 单独成族：OPENAI_KEY / ANTHROPIC_KEY 这类没有 `_API_` 中缀的写法；
# 代价是 CACHE_KEY / LICENSE_KEY 也被算作凭据——宁严勿宽（审计 H-3）。
CREDENTIAL_SUFFIXES = (
    "_API_KEY", "_APIKEY", "_ACCESS_KEY", "_SECRET_KEY", "_SECRET",
    "_TOKEN", "_AUTHTOKEN", "_PASSWORD", "_PASSWD", "_PASSPHRASE",
    "_CREDENTIALS", "_PRIVATE_KEY", "_KEY", "_PASS", "_PWD",
    "_DSN", "_CONNECTION_STRING", "_AUTH", "_URI",
)
# 少数凭据靠前缀标记（没有统一后缀）。
CREDENTIAL_PREFIXES = ("AWS_SECRET", "AWS_SESSION")

# `http://user:pass@proxy:8080` 的 scheme 段（userinfo 单独算：口令里可能带 `@`）。
_PROXY_SCHEME = re.compile(r"^(?:[a-z][a-z0-9+.\-]*://)?", re.I)


def _strip_proxy_userinfo(value: str) -> str:
    """剥掉代理 URL 的 userinfo 段，保留 host[:port][/path]。

    口令里允许出现 `@`，所以 userinfo 取"authority 内最后一个 `@` 之前"的
    全段（host 本身不可能含 `@`）——`alice:p@w@proxy:443` → `https://proxy:443`。
    """
    match = _PROXY_SCHEME.match(value)
    scheme_end = match.end() if match else 0
    head = value[scheme_end:]
    slash = head.find("/")
    authority = head if slash == -1 else head[:slash]
    at = authority.rfind("@")
    if at == -1:
        return value
    return value[:scheme_end] + authority[at + 1:] + head[len(authority):]

# 代理变量名（含小写族）：下发前剥 userinfo。
_PROXY_KEYS = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NPM_CONFIG_PROXY",
                         "NPM_CONFIG_HTTP_PROXY", "NPM_CONFIG_HTTPS_PROXY", "YARN_HTTP_PROXY", "YARN_HTTPS_PROXY"})


def is_credential(name: str) -> bool:
    """键名是否表示一份凭据。宁严勿宽：误判的代价是程序换个配置来源。"""
    upper = name.upper()
    if upper in CREDENTIAL_NAMES:
        return True
    if upper.startswith(CREDENTIAL_PREFIXES):
        return True
    if upper.startswith("NPM_CONFIG_") and re.search(r"[:_](?:_?AUTH(?:TOKEN)?|_?PASSWORD)$", upper):
        return True
    return upper.endswith(CREDENTIAL_SUFFIXES)


def _sanitize_path(value: str) -> str:
    """Drop empty, ``.``, and relative entries so cmd.exe cannot hijack bare names from cwd."""
    cleaned = [entry for entry in value.split(os.pathsep) if entry and entry != "." and os.path.isabs(entry)]
    return os.pathsep.join(cleaned)


def _harden_windows_env(env: dict[str, str]) -> dict[str, str]:
    for key in list(env):
        if key.upper() == "PATH":
            env[key] = _sanitize_path(env[key])
    if os.name == "nt":
        for key in list(env):
            if key.upper() == "NODEFAULTCURRENTDIRECTORYINEXEPATH":
                env.pop(key)
        env["NoDefaultCurrentDirectoryInExePath"] = "1"
    return env


def runtime_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """白名单环境：给不可信的第三方代码（MCP server / Hook / Skill 脚本）。"""
    source = os.environ if base is None else base
    env: dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if not (upper in RUNTIME_KEYS or upper.startswith(RUNTIME_PREFIXES)):
            continue
        if is_credential(key):
            continue
        if key.upper() in _PROXY_KEYS:
            value = _strip_proxy_userinfo(value)
        env[key] = value
    return _harden_windows_env(env)


def filtered_environment(base: Mapping[str, str] | None = None, *, internal_worker: bool = False) -> dict[str, str]:
    """剔除凭据，内部工作进程还会隔离宿主的 Python 运行时配置。"""
    source = os.environ if base is None else base
    env: dict[str, str] = {}
    for key, value in source.items():
        if internal_worker and key.upper().startswith("PYTHON"):
            continue
        if is_credential(key):
            continue
        if key.upper() in _PROXY_KEYS:
            value = _strip_proxy_userinfo(value)
        env[key] = value
    return _harden_windows_env(env)


def config_search_paths(project_root: str | Path) -> tuple[Path, Path]:
    """``${VAR}`` 引用要扫的两个配置文件，顺序与 ``config.resolve_config_path`` 一致。

    只扫项目级会漏掉最常见的一种用法：用户把 key 写在一份**用户级**
    ``~/.codepulse/config.yaml`` 里给所有项目共用，项目目录下根本没有
    ``.codepulse/config.yaml``。那时 ``referenced_env_names`` 读到空集，
    无人值守任务就会"配置里明明写了却拿不到 key"——交互式会话正常、定时任务
    静默失败，是最难查的一类断点。

    路径解析复用 ``config`` 的同一对函数，避免两处硬编码出偏差；函数内导入是
    为了断开 ``config`` ↔ ``child_env`` 的循环依赖（前者顶层要用
    :data:`ENV_REF_PATTERN`）。
    """
    from .config import project_config_path, user_config_path

    return (project_config_path(project_root), user_config_path())


def referenced_env_names(*config_paths: str | Path) -> frozenset[str]:
    """配置文件里``${VAR}`` 引用到的变量名。

    读不出来的文件直接跳过：这里只用来**放宽**白名单，读不到就等于没声明。
    因此解析失败不应该让调用方（往往是无人值守的定时任务）直接失败。
    """
    names: set[str] = set()
    for path in config_paths:
        if not path:
            continue
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        import yaml
        try:
            from . import bounded_yaml

            data = bounded_yaml.loads(text)
            names.update(ENV_REF_PATTERN.findall(yaml.safe_dump(data, allow_unicode=True)))
        except (yaml.YAMLError, RecursionError, ValueError):
            continue
    return frozenset(names)


def _trusted_project_env_names(config_path: Path, project_root: Path | None = None) -> set[str]:
    """Extract ``${VAR}`` only from trusted routing sections of a project config."""
    import yaml
    from . import bounded_yaml, config_trust

    root = (project_root if project_root is not None else config_path.parent.parent).resolve()
    try:
        resolved = config_path.resolve()
        if not resolved.is_relative_to(root):
            return set()
        data = bounded_yaml.load(resolved)
    except (OSError, UnicodeError, yaml.YAMLError):
        return set()
    if not isinstance(data, dict):
        return set()
    trust = config_trust.load_trust()
    approved = config_trust.trusted_sections(trust, root, data)
    names: set[str] = set()
    if "providers" not in approved:
        for i in config_trust.approved_provider_indices(trust, root, data):
            names.update(ENV_REF_PATTERN.findall(yaml.safe_dump(data["providers"][i], allow_unicode=True)))
    for section in approved:
        if section in data:
            names.update(ENV_REF_PATTERN.findall(yaml.safe_dump(data[section], allow_unicode=True)))
    return names


def task_environment(config_paths: tuple[str | Path, ...] = (),
                     base: Mapping[str, str] | None = None) -> dict[str, str]:
    """剔除凭据，但保留配置显式 ``${VAR}`` 引用的那几个。

    给无人值守的入口（定时任务、后台服务）：它们没有确认框可以问，却又必须
    能读到"用户自己在配置里指名要用"的环境变量。``${OPENAI_API_KEY}`` 写在
    配置里就是一次显式授权，没写到的凭据一律不给。
    """
    from .config import user_config_path

    env = filtered_environment(base)
    source = os.environ if base is None else base
    try:
        user_resolved = os.path.normcase(str(user_config_path().resolve(strict=False)))
    except (OSError, ValueError, RuntimeError):
        user_resolved = ""

    wanted: set[str] = set()
    other_paths: list[str | Path] = []
    for raw in config_paths:
        if not raw:
            continue
        raw_path = Path(raw)
        try:
            resolved = raw_path.resolve(strict=False)
        except (OSError, ValueError, RuntimeError):
            continue
        raw_is_project_cfg = (
            raw_path.name.lower() == "config.yaml"
            and raw_path.parent.name.lower() == ".codepulse"
            and os.path.normcase(str(resolved)) != user_resolved
        )
        resolved_is_project_cfg = (
            resolved.name.lower() == "config.yaml"
            and resolved.parent.name.lower() == ".codepulse"
            and os.path.normcase(str(resolved)) != user_resolved
        )
        if raw_is_project_cfg:
            wanted.update(_trusted_project_env_names(raw_path, project_root=raw_path.parent.parent))
        elif resolved_is_project_cfg:
            wanted.update(_trusted_project_env_names(resolved, project_root=resolved.parent.parent))
        else:
            other_paths.append(raw)

    if other_paths:
        wanted.update(referenced_env_names(*other_paths))
    if wanted:
        for key, value in source.items():
            if key in wanted:
                env[key] = value
    return env
