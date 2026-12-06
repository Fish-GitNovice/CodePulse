"""Connect desktop tools using the same project trust boundary as the terminal."""
from __future__ import annotations

import logging
import shlex
import subprocess
from pathlib import Path

from codepulse.config import (load_mcp_servers, project_mcp_server_names, user_config_path)
from codepulse.mcp import MCPManager
from codepulse.mcp import trust as mcp_trust
from codepulse.mcp.catalog_cache import load_cached_tools, resolve_catalog_path

_LOG = logging.getLogger(__name__)
from codepulse.mcp.trust import (
    describe_config,
    is_bundled_server,
    is_trusted,
    load_trust,
    remember_trust,
    server_fingerprint,
)
from codepulse.permission.models import PermissionRequest
from codepulse.request_trace import digest

# 工具服务的三种来源（设置页分组用）：
# bundled = 随应用分发的固定入口；project = 当前项目 .codepulse.yaml；
# user = 用户级 config.yaml（跨项目共享，连接时无需确认）。
MCP_ORIGIN_LABELS = {"bundled": "自带服务", "project": "项目级服务", "user": "用户级服务"}


def mcp_transport_summary(config) -> str:
    """一行说清"这个连接器怎么连"：stdio 给启动命令，http 给地址。

    设置页的行内说明、连接器面板的 tooltip 与配置窗标题下都用它，
    免得同一句话在三处各自拼一遍、三种省略口径。
    """
    if config.type == "stdio":
        return "stdio · " + " ".join([config.command, *config.args])
    return f"http · {config.url}"


def parse_kv_lines(text: str) -> dict[str, str]:
    """把「每行 KEY=VALUE」的文本解析成映射；空行跳过，坏行报错。"""
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if "=" not in line:
            raise ValueError(f"「{line}」不是 KEY=VALUE 格式")
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if not key:
            raise ValueError("KEY 不能为空")
        values[key] = value
    return values


def mcp_definition_from_form(kind: str, endpoint: str, kv_text: str) -> dict:
    """把表单输入折算成 upsert_mcp_server 接受的定义。

    stdio 的启动命令按 /mcp add 同一套规则切词（posix=False + 去引号），
    第一个词是 command，其余进 args；http 只接受一个 URL。
    """
    kv = parse_kv_lines(kv_text)
    if kind == "http":
        definition: dict = {"type": "http", "url": endpoint.strip()}
        if kv:
            definition["headers"] = kv
        return definition
    tokens = [item.strip('"') for item in shlex.split(endpoint, posix=False)]
    if not tokens or not tokens[0].strip():
        raise ValueError("stdio 类型必须提供启动命令")
    definition = {"type": "stdio", "command": tokens[0]}
    if len(tokens) > 1:
        definition["args"] = tokens[1:]
    if kv:
        definition["env"] = kv
    return definition


def mcp_definition_from_config(config) -> dict:
    """把已存的定义折回表单字段，供编辑窗回填。

    ``enabled`` 单独回填：它是"现在是否连接"，不是启动参数的一部分，
    混进 endpoint 文本框里用户就看不出哪段是命令。

    命令用 ``list2cmdline`` 拼：带空格的参数（``"some dir/server.js"``）会被
    加引号，``mcp_definition_from_form`` 的 ``shlex.split(posix=False)`` 再把
    引号剥回去——直接空格拼接的话，改一次别的字段就把参数拆成了两个。
    """
    if config.type == "http":
        definition: dict = {"type": "http", "url": config.url,
                            "headers": dict(config.headers)}
    else:
        definition = {"type": "stdio",
                      "endpoint": subprocess.list2cmdline([config.command, *config.args]),
                      "env": dict(config.env)}
    definition["enabled"] = config.enabled
    return definition


def mcp_server_origins(project, *, user_config=None, configs=None) -> dict[str, str]:
    """给合并后的每个 MCP 服务器标出来源，供设置页分组。

    load_mcp_servers 合并两层后不保留"来自哪层"，这里补上：
    bundled 按指纹精确匹配；项目层定义过的算 project；剩下的来自用户层。
    停用的条目也要标（管理界面得能把它们列出来再启用）。
    """
    project_root = Path(project).resolve()
    project_names = project_mcp_server_names(project_root)
    origins: dict[str, str] = {}
    if configs is None:
        configs = load_mcp_servers(project_root, user_config=user_config, include_disabled=True)
    for config in configs:
        if is_bundled_server(project_root, config):
            origins[config.name] = "bundled"
        elif config.name in project_names:
            origins[config.name] = "project"
        else:
            origins[config.name] = "user"
    return origins


def mcp_config_layer(origin: str) -> str:
    """来源 → 该写哪一层。bundled 的定义就在项目级 .codepulse.yaml 里。

    写入口（upsert / set_enabled / remove）只认 project|user，直接把 origin
    传下去会让 bundled 走 ``*_mcp_server`` 的 ValueError 分支——那个异常在
    界面层没人接，表现为点了按钮什么都不发生。
    """
    return "user" if origin == "user" else "project"


def mcp_storage_location(project, name: str, origin: str, *, user_config=None) -> Path:
    """该服务器的配置落在哪个文件；键名恒为 mcp_servers[name]。"""
    if origin == "user":
        return user_config_path(user_config)
    return Path(project).resolve() / ".codepulse.yaml"


def mcp_server_rows(project, *, user_config=None, trust_path=None, live=None) -> list[dict]:
    """设置页工具服务区 / 连接器面板的展示行（纯数据，不依赖 Qt）。

    包含被停用的条目：管理界面必须看得到它们，否则"停用"就成了单向操作。
    状态优先级：停用覆盖一切（停用服务不会去连，实时结果对它没有意义）；
    其次是实时连接结果（live 摘要来自最近一轮请求的 mcp_summary）；
    bundled/user 层不需要信任确认；项目层按 mcp_trust.yaml 的指纹判断是否待信任。
    """
    project_root = Path(project).resolve()
    configs = load_mcp_servers(project_root, user_config=user_config, include_disabled=True)
    origins = mcp_server_origins(project_root, user_config=user_config, configs=configs)
    trust = load_trust(trust_path)
    live = dict(live or {})
    rows = []
    for config in configs:
        origin = origins[config.name]
        fingerprint = server_fingerprint(config)
        trusted = is_bundled_server(project_root, config) or is_trusted(
            trust, str(project_root), config.name, fingerprint)
        state = live.get(config.name, "")
        if not config.enabled:
            status, tone = "已停用 · 不参与连接", "muted"
        elif state.startswith("连接失败"):
            status, tone = state, "danger"
        elif state.startswith(("已连接", "就绪")):
            status, tone = state, "positive"
        elif origin == "bundled":
            status, tone = "随应用自带 · 无需确认", "muted"
        elif origin == "user":
            status, tone = "全局可用 · 无需确认", "muted"
        elif trusted:
            status, tone = "已信任", "positive"
        else:
            status, tone = "待信任 · 连接时会请求确认", "warning"
        rows.append({
            "name": config.name,
            "origin": origin,
            "origin_label": MCP_ORIGIN_LABELS[origin],
            "config": config,
            "enabled": config.enabled,
            "fingerprint": fingerprint,
            "trusted": trusted,
            "status": status,
            "tone": tone,
            "storage": mcp_storage_location(project_root, config.name, origin, user_config=user_config),
        })
    return rows


class DesktopMCP:
    def __init__(self, project, registry, ask_permission, notify, *, trust_path=None, session_grants=None, user_config=None, catalog_path=None):
        self.project = Path(project).resolve()
        self.registry = registry
        self.ask_permission = ask_permission
        self.notify = notify
        self.trust_path = trust_path
        self.user_config = user_config
        self.session_grants = session_grants if session_grants is not None else set()
        self.catalog_path = resolve_catalog_path(trust_path or mcp_trust.DEFAULT_TRUST_PATH, catalog_path)
        servers = (load_mcp_servers(self.project, user_config=user_config)
                   if user_config is not None else load_mcp_servers(self.project))
        self.manager = MCPManager(servers, cwd=self.project, catalog_path=self.catalog_path)

    def connection_key(self):
        return digest([(config.name, server_fingerprint(config)) for config in self.manager.servers])

    def can_reuse(self, existing):
        """Recheck trust and process health before lending an existing session."""
        if not self.manager.servers:
            return not existing.manager.errors
        project_names = project_mcp_server_names(self.project)
        trust = load_trust(self.trust_path)
        healthy_count = 0
        lazy_servers = getattr(existing.manager, "lazy_servers", {})
        for config in self.manager.servers:
            fingerprint = server_fingerprint(config)
            if (config.name in project_names and not is_bundled_server(self.project, config) and
                    (str(self.project), config.name, fingerprint) not in self.session_grants and
                    not is_trusted(trust, str(self.project), config.name, fingerprint)):
                return False
            client = existing.manager.clients.get(config.name)
            if client is None:
                lazy_cfg = lazy_servers.get(config.name)
                if lazy_cfg is not None and server_fingerprint(lazy_cfg) == fingerprint:
                    healthy_count += 1
                    continue
                # 单个服务连接失败时仍保留其余健康连接，避免每轮全部推倒重连；
                # 但如果没有任何健康或就绪服务存活，下一轮仍应重新尝试。
                if config.name not in existing.manager.errors:
                    return False
                continue
            if client.transport is None or not getattr(client, 'healthy', True):
                return False
            if config.type == 'stdio':
                process = getattr(client.transport, 'process', None)
                if process is None or process.returncode is not None:
                    return False
            healthy_count += 1
        return healthy_count > 0

    def reuse(self, existing):
        self.manager = existing.manager
        for tool in self.manager.tools:
            self.registry.register(tool)

    async def connect(self):
        project_names = project_mcp_server_names(self.project)
        trust = load_trust(self.trust_path)
        allowed = []
        for config in self.manager.servers:
            fingerprint = server_fingerprint(config)
            requires_prompt = (
                config.name in project_names
                and not is_bundled_server(self.project, config)
                and (str(self.project), config.name, fingerprint) not in self.session_grants
                and not is_trusted(trust, str(self.project), config.name, fingerprint)
            )
            if requires_prompt:
                target = (subprocess.list2cmdline([config.command, *config.args])
                          if config.type == "stdio" else config.url)
                request = PermissionRequest(
                    tool_name=config.name,
                    arguments={"type": config.type, "target": target},
                    content=f"项目：{self.project}\n服务：{config.name}\n类型：{config.type}\n{describe_config(config)}",
                    reason="连接项目配置中的工具服务。允许本次仅用于本次连接；允许本会话会在当前会话内记住完整配置，配置变化时重新确认。工具调用仍遵循所选权限模式。",
                    category="mcp_server",
                )
                decision = await self.ask_permission(request)
                if decision not in {"allow_once", "allow_session", "allow_always"}:
                    self.notify(f"未允许连接 {config.name}，本轮无法使用该服务的工具。")
                    continue
                if decision == "allow_always":
                    remember_trust(self.trust_path, str(self.project), config.name, fingerprint)
                elif decision == "allow_session":
                    self.session_grants.add((str(self.project), config.name, fingerprint))
            else:
                cached = load_cached_tools(self.project, config, fingerprint, path=self.catalog_path)
                if cached:
                    self.manager.register_lazy(config, cached)
            allowed.append(config)
        self.manager.servers = allowed
        await self.manager.connect_all()
        for tool in self.manager.tools:
            self.registry.register(tool)
        for name, error in self.manager.errors.items():
            _LOG.warning("MCP server %s failed to connect: %s", name, error)
            self.notify(f"工具服务 {name} 连接失败：{error}")
        for name in self.manager.clients:
            if not self.manager.tools_of(name):
                _LOG.warning("MCP server %s connected with no tools", name)
                self.notify(f"工具服务 {name} 已连接，但没有提供可用工具。")
        return list(self.manager.tools)

    async def close(self):
        await self.manager.close()


def clear_mcp_summary(host, name: str) -> None:
    """Drop stale live status for ``name`` after its config or enabled state changes."""
    summary = getattr(host, "mcp_summary", None)
    if summary is None:
        return
    updated = [(key, value) for key, value in summary if key != name]
    if len(updated) != len(summary):
        host.mcp_summary = updated


def trusted_mcp_config(config, cwd, *, trust_path=None) -> bool:
    """Return True when ``config`` is user-defined, bundled, or trusted for ``cwd``."""
    from codepulse.config import project_mcp_server_names

    root = str(Path(cwd).resolve())
    project_names = project_mcp_server_names(root)
    if config.name not in project_names:
        return True
    if mcp_trust.is_bundled_server(Path(root), config):
        return True
    trust = mcp_trust.load_trust(trust_path)
    return mcp_trust.is_trusted(trust, root, config.name, mcp_trust.server_fingerprint(config))


async def probe_mcp_server(config, cwd, *, trust_path=None, allow_untrusted: bool = False) -> tuple[bool, str, str]:
    """Connect one MCP server temporarily and return ``(ok, badge_summary, detail)``."""
    if not allow_untrusted and not trusted_mcp_config(config, cwd, trust_path=trust_path):
        return (
            False,
            "未信任 · 已跳过连接",
            f"{config.name} 来自项目配置且尚未信任，请先确认「信任此服务」后再测试连接。",
        )
    manager = MCPManager([config], cwd=cwd, catalog_path=resolve_catalog_path(mcp_trust.DEFAULT_TRUST_PATH))
    try:
        tools = await manager.connect_one(config, force=True)
        if tools:
            names = "、".join(tool.name for tool in tools)
            return (
                True,
                f"已连接 · {len(tools)} 个工具",
                f"{config.name} 连接成功，提供 {len(tools)} 个工具：{names}",
            )
        reason = manager.errors.get(config.name) or "没有返回可用工具"
        _LOG.warning("MCP probe failed for %s: %s", config.name, reason)
        return False, f"连接失败 · {reason}", f"{config.name} 连接失败：{reason}"
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        _LOG.warning("MCP probe errored for %s: %s", config.name, reason)
        return False, f"连接失败 · {reason}", f"{config.name} 验证失败：{reason}"
    finally:
        await manager.close()
