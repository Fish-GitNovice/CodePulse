"""Headless capability snapshots; credentials stay in the live configuration."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import load_mcp_servers, project_mcp_server_names
from .mcp import MCPManager
from .mcp.trust import is_bundled_server, is_trusted, load_trust, server_fingerprint


def trusted(project, config, project_names, trust):
    return (config.name not in project_names or is_bundled_server(Path(project), config)
            or is_trusted(trust, str(project), config.name, server_fingerprint(config)))


def snapshot_mcp(project, *, registry=None, trust_path=None):
    if registry is not None:
        configs = {}
        for definition in registry.definitions():
            if not definition['name'].startswith('mcp__'):
                continue
            tool = registry.get(definition['name'])
            if tool is None:
                continue
            config = getattr(tool, 'config', None) or getattr(getattr(tool, 'client', None), 'config', None)
            if config is not None:
                configs[config.name] = config
        return {name: server_fingerprint(config) for name, config in configs.items()}
    root = str(Path(project).resolve())
    project_names, trust = project_mcp_server_names(root), load_trust(trust_path)
    return {config.name: server_fingerprint(config) for config in load_mcp_servers(root)
            if trusted(root, config, project_names, trust)}


def desktop_execution_policy(host):
    project = Path(host.project).resolve()
    registry = getattr(host, 'live_registry', None)
    if registry is not None and Path(registry.cwd).resolve() != project:
        registry = None
    # deliver 不在「启用工具」清单里（它是产物机制的一部分，常开），但提示词
    # 每轮都会要求登记成品；定时任务若照 enabled_tools 裁剪，模型会被要求调用
    # 一个不存在的工具。所以这里显式带上。
    allowed = sorted(set(getattr(host, 'enabled_tools', [])) | {'deliver'})
    from .model_scope import execution_source
    return {**execution_source(host), 'allowed_tools': allowed,
            'mcp_servers': snapshot_mcp(project, registry=registry, trust_path=getattr(host, 'mcp_trust_path', None)),
            'mcp_tool_scope': 'servers'}


async def connect_background_mcp(project, policy, registry, *, trust_path=None):
    root = str(Path(project).resolve())
    approved = policy.get('mcp_servers', {})
    configs = {config.name: config for config in load_mcp_servers(root)}
    project_names, trust = project_mcp_server_names(root), load_trust(trust_path)
    selected, problems = [], []
    for name, fingerprint in approved.items():
        config = configs.get(name)
        if config is None or server_fingerprint(config) != fingerprint:
            problems.append(f'{name} 配置已改变或移除，需要重新授权任务')
        elif not trusted(root, config, project_names, trust):
            problems.append(f'{name} 的项目信任已失效，需要重新确认')
        else:
            selected.append(config)
    manager = MCPManager(selected, cwd=root)
    try:
        tools = await manager.connect_all()
        for tool in tools:
            try:
                registry.register(tool)
            except ValueError as exc:
                problems.append(f'{tool.name} 注册冲突，已跳过：{exc}')
        problems.extend(f'{name} 连接失败' for name in manager.errors)
        return manager, problems
    except BaseException:
        await manager.close()
        raise


def _break_sdk_client_cycles(client: Any) -> None:
    """Drop SDK ``@cached_property`` sub-clients that pin closed transports in cycles."""
    targets = [client]
    client_dict = getattr(client, '__dict__', None)
    if isinstance(client_dict, dict):
        cached = client_dict.pop('_codepulse_no_retry_client', None)
        if cached is not None:
            targets.append(cached)
    for target in targets:
        target_dict = getattr(target, '__dict__', None)
        if not isinstance(target_dict, dict):
            continue
        for attr in ('chat', 'responses', 'messages', 'beta'):
            sub = target_dict.pop(attr, None)
            sub_dict = getattr(sub, '__dict__', None)
            if isinstance(sub_dict, dict):
                sub_dict.pop('completions', None)
                sub_dict.pop('_client', None)


async def close_provider(provider):
    if provider is None:
        return
    client = getattr(provider, '_client', None)
    inner = getattr(client, '_client', None) if client is not None else None
    close = getattr(provider, 'close', None)
    if close is not None:
        await close()
    elif client is not None:
        await client.close()
    if inner is not None and getattr(inner, '_codepulse_owned', False) and not getattr(inner, 'is_closed', True):
        await inner.aclose()
    if client is not None:
        _break_sdk_client_cycles(client)
