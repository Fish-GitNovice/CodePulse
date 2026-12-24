"""首用信任库的共享存储层：MCP / hooks / skills / 子代理共用。

四类资产的"指纹长什么样"各归各的 trust 模块（见各自的 *_fingerprint），
这里只负责"信任记录怎么存"：YAML 结构 `{项目根: {名字: 指纹}}`，读容错、
写加文件锁 + 共享原子写。

这层此前在四个模块里各有一份拷贝，写入耐久性已经漂移——只有 MCP 版
有文件锁与原子替换，其余是裸 write_text：并发双确认会互相覆盖丢记录，
或留下半截 YAML 让下一次 load 静默判空、对已确认资产重问一次。安全
边界的存储不允许四处四种强度，所以收敛到这一份。
"""

from __future__ import annotations

from pathlib import Path

import yaml

from . import bounded_yaml
from .mutations import atomic_write, file_lock


def load(path: str | Path, *, strict: bool = False) -> dict[str, dict[str, str]]:
    """读信任库；文件缺失/损坏按空表处理（重新确认一次，不阻断启动）。"""
    try:
        data = bounded_yaml.load(Path(path))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        if strict:
            raise ValueError("无法读取信任库，已保留原文件") from exc
        return {}
    if strict and (not isinstance(data, dict) or any(
        not isinstance(root, str) or not isinstance(entries, dict)
        or any(not isinstance(name, str) or not isinstance(value, str) for name, value in entries.items())
        for root, entries in data.items()
    )):
        raise ValueError("信任库格式无效，已保留原文件")
    if not isinstance(data, dict):
        return {}
    return {str(root): dict(entries) for root, entries in data.items() if isinstance(entries, dict)}


def is_trusted(trust: dict[str, dict[str, str]], project_root: str, name: str, fingerprint: str) -> bool:
    return trust.get(project_root, {}).get(name) == fingerprint


def remember(path: str | Path, project_root: str, name: str, fingerprint: str) -> None:
    """记录一条信任：加文件锁并原子替换写入，避免并发丢数据或半截文件。"""
    remember_many(path, project_root, {name: fingerprint})


def remember_many(path: str | Path, project_root: str, fingerprints: dict[str, str]) -> None:
    trust_path = Path(path)
    with file_lock(trust_path):
        trust = load(trust_path, strict=True)
        trust.setdefault(project_root, {}).update(fingerprints)
        atomic_write(trust_path, bounded_yaml.dump(trust), mode=0o600)


def revoke(path: str | Path, project_root: str, name: str) -> bool:
    """撤回单条资产信任记录（如插件卸载后不再保留旧指纹信任）。"""
    trust_path = Path(path)
    with file_lock(trust_path):
        trust = load(trust_path, strict=False)
        scope = trust.get(project_root)
        if not isinstance(scope, dict) or name not in scope:
            return False
        scope.pop(name, None)
        if not scope:
            trust.pop(project_root, None)
        atomic_write(trust_path, bounded_yaml.dump(trust), mode=0o600)
        return True


def forget(path: str | Path, project_root: str) -> None:
    """项目被删除/迁移时可以调用；未提供调用方时保留（记录体积可忽略）。"""
    trust_path = Path(path)
    with file_lock(trust_path):
        trust = load(trust_path, strict=True)
        if trust.pop(project_root, None) is not None:
            atomic_write(trust_path, bounded_yaml.dump(trust), mode=0o600)
