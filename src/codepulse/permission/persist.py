"""Persistence for explicit "allow always" decisions."""
from __future__ import annotations

from pathlib import Path
import hashlib
import os
import tempfile
from typing import Any

import yaml
from filelock import FileLock

from .rule import normalize_tool
from .sandbox import PathSandbox
from .trust import PolicyTrust
from .. import bounded_yaml, userdirs


def _local_path(cwd: str | Path) -> Path:
    return Path(cwd).resolve() / ".codepulse" / "permissions.local.yaml"


def _load(target: Path) -> dict[str, Any]:
    return _parse(_read_raw(target))


def _read_raw(target: Path) -> bytes | None:
    try:
        return bounded_yaml.read_bytes(target)
    except FileNotFoundError:
        return None
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError("现有权限配置无法读取，已保留原文件") from exc


def _parse(raw: bytes | None) -> dict[str, Any]:
    try:
        data = bounded_yaml.loads(raw.decode("utf-8")) if raw is not None else None
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ValueError("现有权限配置无法读取，已保留原文件") from exc
    if data is None:
        return {"rules": []}
    if isinstance(data, list):
        # 旧格式：裸 rules 列表。升级成带 additionalDirectories 的字典，
        # 否则加受信任目录时会把已有规则整段丢掉。
        return {"rules": list(data)}
    if not isinstance(data, dict):
        raise ValueError("现有权限配置格式无效，已保留原文件")
    return data


def _write(target: Path, data: dict[str, Any]) -> bytes:
    content: bytes = bounded_yaml.dump(data, sort_keys=False).encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=target.parent, prefix="permissions-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
        return content
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _target_lock(target: Path) -> FileLock:
    uid_suffix = f"-{os.getuid()}" if hasattr(os, "getuid") else ""
    lock_dir = Path(tempfile.gettempdir()) / f"codepulse-locks{uid_suffix}"
    if os.name != "nt":
        if lock_dir.is_symlink():
            raise PermissionError(f"权限锁目录为符号链接，已拒绝：{lock_dir}")
        lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = lock_dir.lstat()
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise PermissionError(f"权限锁目录属主异常，已拒绝：{lock_dir}")
    else:
        lock_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(os.path.normcase(str(target.resolve(strict=False))).encode("utf-8")).hexdigest()[:24]
    lock_path = lock_dir / f"perm-{digest}.lock"
    if os.name != "nt" and lock_path.is_symlink():
        raise PermissionError(f"权限锁文件为符号链接，已拒绝：{lock_path}")
    return FileLock(str(lock_path), thread_local=False)


def persist_local_allow(cwd: str | Path, tool_name: str, content: str,
                        *, trust: PolicyTrust | None = None) -> Path:
    target = _local_path(cwd)
    if not PathSandbox(cwd).contains(target):
        raise ValueError("权限配置路径超出项目，无法保存永久授权")
    with _target_lock(target):
        before = _read_raw(target)
        data = _parse(before)
        rules = data.get("rules")
        if rules is None:
            rules = data["rules"] = []
        if isinstance(rules, dict):
            rules = data["rules"] = [rules]
        if not isinstance(rules, list):
            raise ValueError("现有 rules 必须为列表，已保留原文件")
        normalized_tool = normalize_tool(tool_name)
        entry = {"rule": f"{normalized_tool}({content})", "effect": "allow", "match": "exact"}
        if entry not in rules:
            rules.append(entry)
        after = _write(target, data)
        if trust is not None:
            trust.advance_local(target, before, after)
    return target


def persist_local_directory(cwd: str | Path, directory: str | Path, *,
                            search_only: bool = False, trust: PolicyTrust | None = None) -> Path:
    """搜索授权单独保存，不能扩大普通读写工具的沙箱。"""
    field = "searchDirectories" if search_only else "additionalDirectories"
    target = _local_path(cwd)
    if not PathSandbox(cwd).contains(target):
        raise ValueError("权限配置路径超出项目，无法保存永久授权")
    resolved = Path(directory).expanduser()
    if not resolved.is_absolute():
        resolved = Path(cwd).resolve() / resolved
    resolved = resolved.resolve(strict=False)
    with _target_lock(target):
        before = _read_raw(target)
        data = _parse(before)
        directories = data.get(field)
        if directories is None:
            directories = data[field] = []
        if isinstance(directories, str):
            directories = data[field] = [directories]
        if not isinstance(directories, list):
            raise ValueError(f"现有 {field} 必须为列表，已保留原文件")
        known = set()
        for item in directories:
            if isinstance(item, str) and item.strip():
                candidate = Path(item).expanduser()
                if not candidate.is_absolute():
                    candidate = Path(cwd).resolve() / candidate
                try:
                    known.add(os.path.normcase(str(candidate.resolve(strict=False))))
                except (OSError, ValueError, RuntimeError):
                    continue
        if os.path.normcase(str(resolved)) not in known:
            directories.append(str(resolved))
        after = _write(target, data)
        if trust is not None:
            trust.advance_local(target, before, after)
    return target


def replace_local_directories(cwd: str | Path, directories: list[str]) -> None:
    """Resolve the complete import before replacing this section in one write."""
    target = _local_path(cwd)
    if not PathSandbox(cwd).contains(target):
        raise ValueError("权限配置路径超出项目，无法修改永久授权")
    resolved: dict[str, str] = {}
    for directory in directories:
        path = Path(directory.strip()).expanduser()
        if not path.is_absolute():
            path = Path(cwd).resolve() / path
        value = str(path.resolve(strict=False))
        resolved.setdefault(os.path.normcase(value), value)
    with _target_lock(target):
        data = _load(target)
        if not isinstance(data.get("additionalDirectories", []), (list, str)):
            raise ValueError("现有 additionalDirectories 格式无效，已保留原文件")
        if resolved or "additionalDirectories" in data:
            data["additionalDirectories"] = list(resolved.values())
            _write(target, data)


def local_directories(cwd: str | Path) -> list[Path]:
    """本地权限文件里已登记的附加目录（不含项目根）。"""
    data = _load(_local_path(cwd))
    entries = data.get("additionalDirectories")
    if isinstance(entries, str):
        entries = [entries]
    if not isinstance(entries, list):
        return []
    found: list[Path] = []
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, str) or not item.strip():
            continue
        candidate = Path(item).expanduser()
        if not candidate.is_absolute():
            candidate = Path(cwd).resolve() / candidate
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, ValueError, RuntimeError):
            continue
        key = os.path.normcase(str(resolved))
        if key in seen:
            continue
        seen.add(key)
        found.append(resolved)
    return found


def forget_local_directory(cwd: str | Path, directory: str | Path) -> Path:
    """把目录从本地权限文件的 additionalDirectories 里摘掉。

    与 :func:`persist_local_directory` 对称：目录一旦不在配置里，`RuleSet` 重新
    加载后沙箱就不再把它算作可访问根，agent 也读不到它了。只动这一条，其余规则与
    其他目录原样保留；配置文件里没有这条时也照样把文件写回（保持幂等）。
    """
    target = _local_path(cwd)
    if not PathSandbox(cwd).contains(target):
        raise ValueError("权限配置路径超出项目，无法修改永久授权")
    resolved = Path(directory).expanduser()
    if not resolved.is_absolute():
        resolved = Path(cwd).resolve() / resolved
    resolved = resolved.resolve(strict=False)
    if not target.exists():
        return target
    with _target_lock(target):
        data = _load(target)
        directories = data.get("additionalDirectories")
        if directories is None:
            return target
        if isinstance(directories, str):
            directories = data["additionalDirectories"] = [directories]
        if not isinstance(directories, list):
            raise ValueError("现有 additionalDirectories 必须为列表，已保留原文件")
        target_key = os.path.normcase(str(resolved))
        kept = []
        for item in directories:
            if not isinstance(item, str) or not item.strip():
                continue
            candidate = Path(item).expanduser()
            if not candidate.is_absolute():
                candidate = Path(cwd).resolve() / candidate
            try:
                key = os.path.normcase(str(candidate.resolve(strict=False)))
            except (OSError, ValueError, RuntimeError):
                kept.append(item)
                continue
            if key != target_key:
                kept.append(item)
        if kept != directories:
            data["additionalDirectories"] = kept
            _write(target, data)
    return target


def persist_default_mode(user_dir: str | Path | None, mode: str) -> Path:
    """Persist the user's permission default in the *user* layer.

    ``settings.yaml`` lives in the project and is routinely committed; writing
    the permission mode there lets a repository change another user's default.
    The user-level ``permissions.yaml`` is trusted by :class:`RuleSet` and is
    never shared with the repository.
    """
    if mode not in {"default", "acceptEdits", "plan", "bypassPermissions"}:
        raise ValueError(f"未知权限模式：{mode}")
    target = (Path(user_dir).expanduser() / "permissions.yaml"
              if user_dir is not None else userdirs.path("permissions.yaml"))
    with _target_lock(target):
        data = _load(target)
        data["defaultMode"] = mode
        _write(target, data)
    return target


def user_permissions_path(user_dir: str | Path | None = None) -> Path:
    """用户级全局权限配置文件（~/.codepulse/permissions.yaml）。"""
    return (
        Path(user_dir).expanduser() / "permissions.yaml"
        if user_dir is not None
        else userdirs.path("permissions.yaml")
    )


def list_user_rules(user_dir: str | Path | None = None) -> list[dict[str, str]]:
    """读取用户级 Allow / Deny 权限规则列表。"""
    target = user_permissions_path(user_dir)
    if not target.exists():
        return []
    try:
        data = _load(target)
    except ValueError:
        return []
    entries = data.get("rules")
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return []
    result: list[dict[str, str]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        rule_text = str(item.get("rule") or "").strip()
        effect = str(item.get("effect") or "").strip().lower()
        if rule_text and effect in {"allow", "deny"}:
            result.append({"rule": rule_text, "effect": effect})
    return result


def snapshot_rule(item: dict[str, str]) -> dict[str, str]:
    """Validate the exported expression and its optional display fields together."""
    from .rule import _parse_entry

    tool = item.get("tool", "").strip()
    pattern = item.get("pattern") or "*"
    expr = item.get("rule", "").strip() or (tool if pattern == "*" else f"{tool}({pattern})")
    entry = {"rule": expr, "effect": item.get("effect", "allow")}
    parsed = _parse_entry(entry, Path("permissions.yaml"))
    if (parsed is None or (tool and normalize_tool(tool) != parsed.tool)
            or ("pattern" in item and pattern != parsed.pattern)):
        raise ValueError("权限规则格式无效或与显示字段不一致")
    return entry


def import_user_rules(user_dir: str | Path | None, items: list[dict[str, str]]) -> list[str]:
    """Replace a complete rules section or preserve it when any grant is unavailable."""
    entries = [snapshot_rule(item) for item in items]
    target = user_permissions_path(user_dir)
    with _target_lock(target):
        data = _load(target)
        rules = data.get("rules", [])
        if isinstance(rules, dict):
            rules = [rules]
        if not isinstance(rules, list) or any(not isinstance(r, dict) for r in rules):
            raise ValueError("现有规则格式无效，已保留原文件")
        existing = {(str(r.get("effect", "")).lower(), str(r.get("rule", "")).strip()): r for r in rules}
        skipped = [e["rule"] for e in entries if e["effect"] == "allow" and ("allow", e["rule"]) not in existing]
        if skipped:
            return skipped
        # Preserve local match mode and other metadata omitted from the snapshot.
        updated = [existing.get((e["effect"], e["rule"]), e) for e in entries]
        if updated != rules:
            data["rules"] = updated
            _write(target, data)
    return []


def persist_user_rule(
    user_dir: str | Path | None,
    effect: str,
    tool_name: str,
    pattern: str = "*",
) -> Path:
    """向用户级权限文件追加一条 Allow / Deny 规则（自动校验语法并去重）。"""
    from .rule import _parse_entry

    clean_effect = str(effect or "").strip().lower()
    if clean_effect not in {"allow", "deny"}:
        raise ValueError("规则动作必须为 allow 或 deny")
    normalized_tool = normalize_tool(tool_name)
    if not normalized_tool:
        raise ValueError("工具名称不能为空")
    clean_pattern = str(pattern or "").strip()
    rule_expr = normalized_tool if clean_pattern in {"", "*"} else f"{normalized_tool}({clean_pattern})"
    target = user_permissions_path(user_dir)
    entry = {"rule": rule_expr, "effect": clean_effect}
    if _parse_entry(entry, target) is None:
        raise ValueError("规则格式无效")
    with _target_lock(target):
        data = _load(target)
        rules = data.get("rules")
        if rules is None:
            rules = data["rules"] = []
        if isinstance(rules, dict):
            rules = data["rules"] = [rules]
        if not isinstance(rules, list):
            raise ValueError("现有 rules 必须为列表，已保留原文件")
        if not any(isinstance(item, dict) and str(item.get("rule") or "").strip() == rule_expr
                   and str(item.get("effect") or "").strip().lower() == clean_effect for item in rules):
            rules.append(entry)
        _write(target, data)
    return target


def _remove_rule_from_file(
    target: Path,
    rule_expr: str,
    effect: str,
    *,
    trust: PolicyTrust | None = None,
) -> bool:
    if not target.exists():
        return False
    with _target_lock(target):
        if not target.exists():
            return False
        before = _read_raw(target)
        data = _parse(before)
        rules = data.get("rules")
        if not isinstance(rules, list):
            return False
        clean_rule = str(rule_expr or "").strip()
        clean_effect = str(effect or "").strip().lower()
        kept = [
            item for item in rules
            if not (
                isinstance(item, dict)
                and str(item.get("rule") or "").strip() == clean_rule
                and str(item.get("effect") or "").strip().lower() == clean_effect
            )
        ]
        if len(kept) == len(rules):
            return False
        data["rules"] = kept
        after = _write(target, data)
        if trust is not None:
            trust.advance_local(target, before, after)
    return True


def remove_user_rule(user_dir: str | Path | None, rule_expr: str, effect: str) -> bool:
    """从用户级权限文件移除指定的 Allow / Deny 规则。"""
    return _remove_rule_from_file(user_permissions_path(user_dir), rule_expr, effect)


def remove_scoped_rule(
    cwd: str | Path,
    scope: str,
    rule_expr: str,
    effect: str,
    *,
    user_dir: str | Path | None = None,
    trust: PolicyTrust | None = None,
) -> bool:
    """Remove a matching rule from user, project, or local permissions.yaml."""
    clean_scope = str(scope or "").strip().lower()
    if clean_scope == "user":
        return remove_user_rule(user_dir, rule_expr, effect)
    root = Path(cwd).resolve()
    if clean_scope == "project":
        target = root / ".codepulse" / "permissions.yaml"
    elif clean_scope == "local":
        target = _local_path(root)
    else:
        raise ValueError("规则范围必须为 user、project 或 local")
    if not PathSandbox(root).contains(target):
        raise ValueError("权限配置路径超出项目，无法修改规则")
    return _remove_rule_from_file(target, rule_expr, effect, trust=trust if clean_scope == "local" else None)
