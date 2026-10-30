"""Which model catalogue a workspace offers in the composer.

A catalogue is a ``config.yaml`` file with a ``providers:`` list. Two scopes:

``workspace``
    每个工作区优先用自己的 ``<项目>/.codepulse/config.yaml``；没有就继承用户级
    ``~/.codepulse/config.yaml``。仓库随配置分发、不同项目接不同中转时用它。

``global``
    所有工作区都读同一份 ``~/.codepulse/config.yaml``，各工作区的配置文件留在
    磁盘上但不再参与解析。想让"切到哪个空间都是同一份模型清单"时用它。

模块保持 Qt-free：桌面端、设置页与测试共用同一套判定，避免"哪份文件算数"这件事
在几个地方各写一遍。路径比较一律走 :func:`same_path`，Windows 的大小写与斜杠差异
不能把同一份文件认成两份。
"""
from __future__ import annotations

import os
from pathlib import Path

from .config import project_config_path, user_config_path

WORKSPACE = "workspace"
GLOBAL = "global"
DEFAULT = WORKSPACE

# (值, 标题, 说明)；设置页直接按这个顺序渲染。
CHOICES = (
    (WORKSPACE, "跟随工作区", "每个工作区用自己的模型清单；没有配置时沿用全局默认"),
    (GLOBAL, "所有工作区统一", "全部工作区共用一份模型清单，忽略各工作区自己的配置"),
)


def normalize(value) -> str:
    """把存储值收敛成两个合法取值；坏数据一律退回默认。"""
    text = str(value or "").strip().casefold()
    return GLOBAL if text == GLOBAL else WORKSPACE


def user_path(user_config: str | Path | None = None) -> Path:
    """用户级（全局）模型配置的位置。"""
    return user_config_path(user_config)


def same_path(left: str | Path | None, right: str | Path | None) -> bool:
    if left is None or right is None:
        return False
    try:
        return os.path.normcase(str(Path(left).resolve(strict=False))) == os.path.normcase(
            str(Path(right).resolve(strict=False)))
    except (OSError, ValueError, RuntimeError):
        return False


def catalogue_path(project: str | Path, scope, *, user_config: str | Path | None = None) -> Path | None:
    """当前该读哪份配置；一份都不存在时返回 ``None``。

    与 :func:`codepulse.config.resolve_config_path` 的区别只有 ``global`` 这一档：
    它不理会工作区自己的文件。
    """
    if normalize(scope) == GLOBAL:
        path = user_path(user_config)
        return path if path.is_file() else None
    project_file = project_config_path(project)
    if project_file.is_file():
        return project_file
    fallback = user_path(user_config)
    return fallback if fallback.is_file() else None


def save_path(project: str | Path, scope, *, user_config: str | Path | None = None) -> Path:
    """保存模型配置时该落到哪个文件。

    口径是"你看到的就是你改的"：已有一份生效配置就写回它；一份都没有时，
    ``global`` 档新建用户级文件，``workspace`` 档新建项目文件。
    """
    existing = catalogue_path(project, scope, user_config=user_config)
    if existing is not None:
        return existing
    return user_path(user_config) if normalize(scope) == GLOBAL else project_config_path(project)


def describe(path: str | Path | None, project: str | Path, *,
             user_config: str | Path | None = None) -> tuple[str, str]:
    """给界面用的「清单来源」短标签：(标题, 副标题)。"""
    if path is None:
        return ("尚未配置模型", "还没有可用的模型清单")
    if same_path(path, user_path(user_config)):
        return ("全局配置", "所有工作区共用")
    if same_path(path, project_config_path(project)):
        return ("工作区配置", Path(project).name or str(project))
    target = Path(path)
    if target.parent.name == ".codepulse" and target.name == "config.yaml":
        # 上一个工作区借来的清单：说清楚它属于谁，比只给一个文件名有用。
        return ("其他工作区配置", target.parent.parent.name or str(target.parent.parent))
    return ("自定义配置", target.name)


def execution_source(host) -> dict[str, str]:
    """冻结实际清单路径，不保存凭据，也不在任务执行时重新猜测来源。"""
    project = getattr(host, 'project', None) or host.cwd
    scope = normalize(getattr(host, 'model_scope', WORKSPACE))
    resolver = getattr(host, '_model_config_path', None)
    path = resolver() if callable(resolver) else save_path(
        project, scope, user_config=getattr(host, 'user_config_path', None))
    return {'model_scope': scope, 'model_config_path': str(Path(path).resolve())}


def validate_execution_source(policy) -> dict[str, str]:
    """旧任务没有来源字段时保持兼容；显式来源无效时拒绝静默回退。"""
    if 'model_scope' not in policy and 'model_config_path' not in policy:
        return {}
    scope = policy.get('model_scope')
    if scope not in (WORKSPACE, GLOBAL):
        raise ValueError('定时执行模型来源无效，请重新选择模型')
    source = {'model_scope': scope}
    if 'model_config_path' in policy:
        path = policy['model_config_path']
        if (not isinstance(path, str) or not path or len(path) > 32768
                or '\x00' in path or not Path(path).is_absolute()):
            raise ValueError('定时执行模型配置路径无效，请重新选择模型')
        source['model_config_path'] = str(Path(path).resolve())
    return source


def load_execution_config(project, policy):
    from .config import (ConfigError, _config_from_mapping, _config_project_root,
                         _read_config_mapping, apply_config_trust, load_effective)

    source = validate_execution_source(policy)
    if not source:
        return load_effective(project)
    path = Path(source['model_config_path']) if source.get('model_config_path') else (
        user_path() if source['model_scope'] == GLOBAL else project_config_path(project))
    if not path.is_file():
        raise ConfigError('创建任务时的模型配置来源已不存在，请更新任务以重新授权')
    # 借用其他工作区的清单也必须通过那个工作区的信任门。
    raw = _read_config_mapping(path)
    safe = apply_config_trust(raw, path=path, project_root=_config_project_root(path, None))
    if isinstance(raw, dict) and raw.get('providers') != safe.get('providers'):
        raise ConfigError('模型连接的路由信任已失效，请确认配置后重新授权任务')
    return _config_from_mapping(safe)


def merge_catalogues(groups) -> list:
    """把多份清单并成一份，供「所有工作区统一」播种时使用。

    模型是**整体**的东西：切到统一档不该只看见手上这一份，别的工作区用过的
    模型得跟过来。去重口径是「模型 + 入口 + 协议」——连接名不同但入口相同
    （换过显示名、重新加过一遍）不该在下拉里出现两行同名模型；换了中转站的
    同名模型则各自保留。顺序按传入分组，第一组（当前工作区）排在最前面。
    """
    merged, seen = [], set()
    for group in groups:
        for provider in group or ():
            key = (getattr(provider, "model", ""),
                   str(getattr(provider, "base_url", None) or "").rstrip("/"),
                   getattr(provider, "protocol", ""))
            if key in seen:
                continue
            seen.add(key)
            merged.append(provider)
    return merged


def is_user_level(path: str | Path | None, user_config: str | Path | None = None) -> bool:
    return same_path(path, user_path(user_config))
