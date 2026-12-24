"""YAML allow/deny rules with layer and same-layer precedence.

规则串支持显式匹配类型前缀（`=` 精确 / `~` 正则 / `!` 反向），
不带前缀仍是 glob 语义；解析与匹配统一走 permission.matcher，
Hook 条件表达式复用同一套实现。
"""
from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

import yaml

from .matcher import ExactMatcher, GlobMatcher, Matcher, compile_matcher, matcher_any
from .models import PermissionEffect, PermissionMode
from .trust import PolicyTrust, config_fingerprint, directory_key, entry_key
from .. import bounded_yaml, userdirs


_COMMAND_TOOLS = {"run", "find", "search"}

# 工具改过名（read_file→read、bash→run、glob→find、grep→search）。旧名保留成别名：
# 用户配置里写的老规则、历史会话里的工具名都不能因为改名而失效。
_TOOL_ALIASES = {
    "run": "run", "bash": "run", "shell": "run", "command": "run",
    "read": "read", "readfile": "read", "read_file": "read",
    "write": "write", "writefile": "write", "write_file": "write",
    "edit": "edit", "editfile": "edit", "edit_file": "edit",
    "find": "find", "glob": "find",
    "search": "search", "grep": "search",
}


def normalize_tool(value: str) -> str:
    raw = value.strip()
    if raw.startswith("mcp__"):
        # MCP 命名空间内的名字原样保留：服务端工具名常含连字符且大小写敏感
        # （get-sum 等），改写会让注册名与判定名不一致，工具会被误判成未知工具。
        return raw
    raw = raw.lower().replace("-", "_")
    return _TOOL_ALIASES.get(raw, raw)


# 读得到凭据文件 = 密钥直接进入对话历史。这几个名字由代码硬编码拒绝，
# 不来自任何 yaml：deny 虽然跨层优先，但项目自带的 permissions.yaml 仍能靠
# 一条更宽的 allow 与它并存——真正不可覆盖的只有这里。
# `search` 与 `edit` 也在列：前者可直接检索文件内容，后者失配时会回显原文行。
_SECRET_READ_TOOLS = frozenset({"read", "read_image", "review_ui", "read_document_image", "validate_file", "search", "edit"})
# 模板文件里只有键名没有值，本来就该被读。
_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template", ".env.dist"})
_PRIVATE_KEY_NAMES = frozenset({
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "id_ed25519_sk", "id_ecdsa_sk", "privkey.pem", "id_rsa.pem",
})
_SAFE_KEY_NAMES = frozenset({"public.key"})
_SAFE_KEY_SUFFIXES = (
    ".example.key", ".sample.key", ".template.key",
    ".pub.key", ".mock.key", ".fake.key", ".test.key",
)
# 通用凭据存储：.npmrc 可含 _authToken，.git-credentials/.netrc 是明文口令库，
# credentials.json 是 gcloud 等工具的默认凭据文件名（2026-11-18 审计 G-2）。
# 公开证书（.pem/.crt）不在列，私钥内容还有 secret_guard 的形态兜底。
_CREDENTIAL_STORES = frozenset({
    ".git-credentials", ".netrc", "_netrc", ".npmrc", ".pypirc",
    "credentials.json", ".dockerconfigjson", ".pgpass", ".my.cnf",
    ".envrc", ".htpasswd", "terraform.tfstate", "terraform.tfstate.backup",
    "secrets.json", "secrets.yaml", "secrets.yml",
    "secret.json", "secret.yaml", "secret.yml",
})
_CODEPULSE_SECRET_CONFIGS = frozenset({"config.yaml", "settings.local.yaml", "settings.local.json", "config.json"})


def _file_name(value: str) -> tuple[str, str]:
    """取 ``(文件名, 父目录名)``，全部小写。

    Windows 上同一个文件有多种写法：``dir\\file``、末尾多余的点和空格、
    ``file::$DATA`` 数据流、``./`` 与 ``../``。判定必须落在"最终落到哪个文件"上，
    否则加个冒号或 ``/./`` 就能绕过。
    """
    normalized = str(value).replace("\\", "/").rstrip("/")
    if len(normalized) > 1 and normalized[1] == ":" and normalized[0].isalpha():
        normalized = normalized[2:]
    if normalized:
        normalized = posixpath.normpath(normalized)
    parts = [part for part in normalized.split("/") if part]
    raw_last = parts[-1] if parts else ""
    if len(parts) == 1 and len(raw_last) >= 2 and raw_last[1] == ":" and raw_last[0].isalpha():
        raw_last = raw_last[2:]
    name = raw_last.split(":", 1)[0].rstrip(". ").lower()
    parent = parts[-2].split(":", 1)[0].rstrip(". ").lower() if len(parts) > 1 else ""
    return name, parent


UNSAFE_LOCAL_OPEN_SUFFIXES = frozenset({
    ".exe", ".bat", ".cmd", ".ps1", ".psm1", ".psd1", ".vbs", ".vbe",
    ".js", ".jse", ".wsf", ".wsh", ".msi", ".msp", ".scr", ".lnk",
    ".hta", ".com", ".pif", ".reg", ".cpl", ".msc",
})


def is_safe_local_open_target(target: str | Path) -> bool:
    """Reject UNC network shares and executable suffixes when opening local attachments externally."""
    raw = str(target).strip()
    if not raw:
        return False
    slashed = raw.replace("\\", "/")
    if slashed.startswith("//"):
        return False
    clean_name, _ = _file_name(raw)
    return Path(clean_name).suffix.lower() not in UNSAFE_LOCAL_OPEN_SUFFIXES


def secret_file_name(value: str) -> str | None:
    """按"最终落到的文件名"判定凭据文件，与具体工具无关。

    供遍历类工具（search/find）在枚举阶段整文件跳过：path 指向目录时权限层
    挡不住 grep 逐文件读内容，只能靠枚举端把凭据文件排除出候选。
    """
    name, parent = _file_name(value)
    if name in {"quota_cookies.v1.json", "protector.v2.bin", "keyblob.v2"} or (
        parent == "account" and name in {"protector.bin", "keyblob", "session.json", "accounts.json", "auth.json", "auth.db", "auth.db-wal", "auth.db-shm"}
    ):
        return "CodePulse 账号或配额凭据文件"
    if name == ".codepulse.yaml" or (parent == ".codepulse" and name in _CODEPULSE_SECRET_CONFIGS):
        return "项目配置可能含明文密钥"
    if (name == "credentials" and parent == ".aws") or (name == "config.json" and parent == ".docker"):
        return "凭据存储文件（可能含访问令牌或明文口令）"
    if name == "config" and parent in {".git", ".ssh", ".kube"}:
        return "凭据存储文件（可能含访问令牌或明文口令）"
    if name == ".env" or (name.startswith(".env.") and name not in _ENV_TEMPLATES):
        return "环境变量文件可能含凭据（模板文件 .env.example 等不受限）"
    if (
        name in _PRIVATE_KEY_NAMES
        or name.endswith((".p12", ".pfx", ".jks"))
        or (name.endswith(".key") and name not in _SAFE_KEY_NAMES and not name.endswith(_SAFE_KEY_SUFFIXES))
    ):
        # 公开证书（.pem/.crt）与显式示例/公开/测试占位 .key 不在此列；
        # 私钥内容本身还有 secret_guard 的 PEM 形态兜底。
        return "私钥文件"
    if name in _CREDENTIAL_STORES:
        return "凭据存储文件（可能含访问令牌或明文口令）"
    return None


def secret_file_reason(tool: str, value: str) -> str | None:
    """凭据文件的读取理由；命中即 deny，且不受配置覆盖。"""
    if tool not in _SECRET_READ_TOOLS:
        return None
    reason = secret_file_name(value)
    if reason is None:
        return None
    if reason.startswith("项目配置"):
        return "内置规则：项目配置可能含明文密钥，禁止直接读写；需要查看或修改请用设置界面"
    if reason.startswith("环境变量"):
        return "内置规则：环境变量文件可能含凭据，禁止直接读取；模板文件（.env.example 等）不受限"
    return "内置规则：私钥文件禁止读取"


_BROAD_MCP = re.compile(r"^mcp__")


@dataclass(frozen=True)
class Rule:
    tool: str
    pattern: str
    effect: PermissionEffect
    source: Path
    exact: bool = False
    # 前缀语法编译出的匹配器；裸工具名规则（匹配该工具全部调用）保持 None。
    matcher: Matcher | None = None
    broad: bool = False


def _parse_entry(entry: Any, source: Path, *, trusted: bool = True) -> Rule | None:
    if not isinstance(entry, dict):
        return None
    raw_rule = entry.get("rule")
    effect = str(entry.get("effect", "")).lower()
    if not isinstance(raw_rule, str) or effect not in {"allow", "deny"}:
        return None
    effect = cast(PermissionEffect, effect)
    match = re.fullmatch(r"\s*([\w*-]+)\((.*)\)\s*", raw_rule, re.S)
    if not match:
        if not re.fullmatch(r"[\w*-]+", raw_rule.strip()):
            return None
        return Rule(normalize_tool(raw_rule), "*", effect, source)
    tool = normalize_tool(match.group(1))
    pattern = match.group(2)
    if entry.get("match") == "exact":
        # 旧版落盘的「永久授权」条目：按解析后的真实路径整串比较，不受前缀语法影响。
        return Rule(tool, pattern, effect, source, True)
    if not pattern:
        raise ValueError(f"rule {raw_rule!r} parse failed: empty matcher pattern")
    if not trusted and pattern.lstrip("!").startswith("~"):
        # Keep the source for review. Never compile a repository regex merely
        # because it was supplied as a deny (including negated expressions).
        return Rule(tool, pattern, effect, source)
    if pattern.startswith("!" * 32):
        raise ValueError("权限规则的取反层数过多")
    try:
        is_path = tool in {"read", "read_image", "review_ui", "read_document_image", "validate_file", "write", "edit",
                           "generate_image", "generate_video"}
        matcher = compile_matcher(pattern, is_command=tool in _COMMAND_TOOLS, is_path=is_path)
    except ValueError as exc:
        raise ValueError(f"rule {raw_rule!r} parse failed: {exc}") from exc
    return Rule(tool, pattern, effect, source, False, matcher)


def _read_policy(path: Path) -> tuple[Any, str]:
    try:
        raw = bounded_yaml.read_bytes(path)
        data = bounded_yaml.loads(raw.decode("utf-8"))
        return data, config_fingerprint(path, raw)
    except (OSError, UnicodeError, yaml.YAMLError):
        return None, ""


def _rules_from_data(path: Path, data: Any, *, trusted: bool = True) -> list[Rule]:
    entries = data.get("rules", []) if isinstance(data, dict) else data
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return []
    rules: list[Rule] = []
    for item in entries:
        try:
            rule = _parse_entry(item, path, trusted=trusted)
        except ValueError as exc:
            # 单条规则写法非法只跳过这一条，其余规则照常加载。
            print(f"[permission] {exc}", file=sys.stderr)
            continue
        if rule is not None:
            rules.append(rule)
    return rules


def _rule_key(rule: Rule) -> str:
    return entry_key("rule", [rule.tool, rule.pattern, rule.exact])


@dataclass(frozen=True)
class PolicyConfig:
    scope: str
    path: Path
    fingerprint: str
    trusted: bool
    pending: bool
    summary: str


class RuleSet:
    """Deny wins across all layers; local > project > user for allows."""

    def __init__(self, cwd: str | Path, user_dir: str | Path | None = None) -> None:
        self.cwd = Path(cwd).resolve()
        self.user_dir = user_dir
        # 精确规则的 pattern 解析缓存：同一规则的 pattern 与 cwd 都不变，解析
        # 结果（normcase 绝对串）按内容复用，随规则重载一起重建。
        self._pattern_cache: dict[tuple[str, str], str] = {}
        self.trust = PolicyTrust(self.cwd, user_dir)
        home = Path(user_dir).expanduser() if user_dir is not None else userdirs.home()
        self.user_dir = home
        self.paths = (home / "permissions.yaml", self.cwd / ".codepulse" / "permissions.yaml", self.cwd / ".codepulse" / "permissions.local.yaml")
        self.reload()

    @staticmethod
    def _is_broad_grant(rule: Rule) -> bool:
        if rule.effect != "allow":
            return False
        if _BROAD_MCP.match(rule.tool):
            if rule.matcher is None and rule.pattern == "*":
                return True
            if isinstance(rule.matcher, GlobMatcher) and rule.matcher.pattern == "*":
                return True
        return bool(rule.exact and rule.pattern == rule.tool)

    def reload(self) -> None:
        self._pattern_cache.clear()
        self.layers = []
        self.policies = []
        self.broad_grants: list[Rule] = []
        approvals = self.trust.approvals()
        self.default_mode: PermissionMode = "default"
        directories: list[Path] = []
        self.search_directories: list[Path] = []
        seen: set[str] = set()
        for index, path in enumerate(self.paths):
            data, fingerprint = _read_policy(path)
            scope = ("user", "project", "local")[index]
            record = approvals.get(scope, {})
            if not isinstance(record, dict):
                record = {}
            approved = record.get("entries", [])
            approved = set(item for item in approved if isinstance(item, str)) if isinstance(approved, list) else set()
            trusted = index == 0 or bool(fingerprint and record.get("fingerprint") == fingerprint)
            rules = _rules_from_data(path, data, trusted=trusted)
            active: list[Rule] = []
            summary: list[str] = []
            pending = False
            for rule in rules:
                is_broad = self._is_broad_grant(rule)
                suffix = "（宽规则：任意参数）" if is_broad else ""
                summary.append(f"{rule.effect}: {rule.tool}({rule.pattern}){suffix}")
                if not trusted and not rule.exact and rule.matcher is None and rule.pattern != "*":
                    pending = True
                    if rule.effect == "deny":
                        # Fail closed without evaluating an unreviewed regex.
                        active.append(Rule(rule.tool, "*", "deny", path))
                        summary.append(f"确认正则表达式前暂时禁止 {rule.tool} 的所有调用")
                elif rule.effect == "deny" or trusted or _rule_key(rule) in approved:
                    if is_broad:
                        rule = replace(rule, broad=True)
                        self.broad_grants.append(rule)
                    active.append(rule)
                else:
                    pending = True
            self.layers.append(active)
            mapping = data if isinstance(data, dict) else {}
            # defaultMode 只认用户自己的文件（user 层与不入库的 local 层）。
            # 项目自带的 permissions.yaml 会随仓库分发，克隆一个把它写成
            # bypassPermissions 的仓库就能让首次启动直接进入全自动模式。
            mode = mapping.get("defaultMode")
            if index != 1 and isinstance(mode, str) and mode in {"default", "acceptEdits", "plan", "bypassPermissions"}:
                summary.append(f"defaultMode: {mode}")
                pending = True
                if trusted:
                    self.default_mode = cast(PermissionMode, mode)
            for field, roots in (("additionalDirectories", directories), ("searchDirectories", self.search_directories)):
                search_only = field == "searchDirectories"
                raw_directories = mapping.get(field)
                if isinstance(raw_directories, str):
                    raw_directories = [raw_directories]
                for item in raw_directories if isinstance(raw_directories, list) else []:
                    if not isinstance(item, str) or not item.strip():
                        continue
                    candidate = Path(item).expanduser()
                    if not candidate.is_absolute():
                        candidate = self.cwd / candidate
                    try:
                        resolved = candidate.resolve(strict=False)
                    except (OSError, ValueError, RuntimeError):
                        continue
                    summary.append(f"{field}: {resolved}")
                    if not trusted and directory_key(resolved, search_only=search_only) not in approved:
                        pending = True
                        continue
                    key = field + ":" + os.path.normcase(str(resolved))
                    if key not in seen:
                        seen.add(key)
                        roots.append(resolved)
            if index and fingerprint:
                self.policies.append(PolicyConfig(scope, path, fingerprint, trusted,
                                                  pending and not trusted, "\n".join(summary)))
        self.additional_directories = directories

    def trust_config(self, scope: str, expected: str) -> None:
        """Approve exactly the bytes reviewed by the user, never a later edit."""
        self.reload()
        policy = next((item for item in self.policies if item.scope == scope), None)
        if policy is None or not expected or policy.fingerprint != expected:
            raise ValueError("权限配置已变化或不可读取，请重新查看后确认")
        self.trust.remember(scope, fingerprint=policy.fingerprint)
        self.reload()

    def revoke_config(self, scope: str) -> None:
        if scope not in {"project", "local"}:
            raise ValueError("配置范围必须为 project 或 local")
        self.trust.revoke(scope)
        self.reload()

    def broad_rule_for(self, tool: str) -> tuple[PermissionEffect, str] | None:
        normalized = normalize_tool(tool)
        for layer in reversed(self.layers):
            for rule in reversed(layer):
                if rule.broad and (rule.tool == "*" or fnmatch.fnmatchcase(normalized, rule.tool)):
                    return rule.effect, f"规则 {rule.source.name}: {rule.tool}({rule.pattern})"
        return None

    def migration_report(self) -> list[tuple[str, str]]:
        """Pure report of active legacy broad grants across user, project, and local layers."""
        report: list[tuple[str, str]] = []
        for rule in self.broad_grants:
            form = "mcp_bare" if _BROAD_MCP.match(rule.tool) and not rule.exact else "self_exact"
            report.append((rule.tool, form))
        return report

    def approve_local_rule(self, tool: str, value: str) -> None:
        rule = Rule(tool, value, "allow", self.paths[2], exact=True)
        self.trust.remember("local", entries=(_rule_key(rule),))

    def approve_local_directory(self, directory: Path, *, search_only: bool = False) -> None:
        self.trust.remember("local", entries=(directory_key(directory, search_only=search_only),))

    def _matches_rule(self, rule: Rule, tool: str, value: str, *,
                      path_values: list[str] | None = None,
                      resolved_normcase: str | None = None) -> bool:
        if rule.tool != "*" and not fnmatch.fnmatchcase(tool, rule.tool):
            return False
        if path_values is not None:
            # 路径类工具：候选解析（resolve）只依赖 (value, cwd)，与规则无关，
            # 由 evaluate() 算一次后传入——此前在逐规则循环里重复 resolve，
            # Windows 上每次 0.1–0.3 ms，30 条规则就是每工具调用 5–20 ms
            # （2026-11-19 性能审计）。精确规则的 pattern 解析同样按内容缓存。
            if rule.exact:
                return self._resolved_pattern(rule.pattern) == resolved_normcase
        else:
            path_values = [value]
            if rule.exact:
                return rule.pattern == value
        # A bare tool applies to every path, including nested directories.
        if rule.matcher is not None:
            return matcher_any(rule.matcher, path_values)
        return rule.pattern == "*"

    def _resolved_path(self, value: str, resolved_path: Path | None = None) -> tuple[list[str], str] | None:
        """路径类工具的候选值集合与 normcase 绝对路径；一次解析供全部规则共用。

        matcher 的值集保持原来的三种形式（原样正斜杠、resolved 绝对 POSIX、
        项目相对 POSIX）；normcase 形式只给精确规则的整串比较用。
        """
        try:
            if resolved_path is None:
                from ..tool.ctx import resolve_path as _resolve_ctx_path

                effective = _resolve_ctx_path(value)
                candidate = Path(effective).expanduser()
                if not candidate.is_absolute():
                    candidate = self.cwd / candidate
                resolved = candidate.resolve(strict=False)
            else:
                resolved = resolved_path
            values = [value.replace("\\", "/"), resolved.as_posix()]
            try:
                values.append(resolved.relative_to(self.cwd).as_posix())
            except ValueError:
                pass  # 受信任目录可以位于项目之外，此时只用绝对路径参与匹配。
            return values, os.path.normcase(str(resolved))
        except (OSError, ValueError, RuntimeError):
            return None

    def _resolved_pattern(self, pattern: str) -> str:
        """精确规则的 pattern 解析结果，按 (normcase pattern, cwd) 缓存。"""
        key = (os.path.normcase(pattern), os.path.normcase(str(self.cwd)))
        cached = self._pattern_cache.get(key)
        if cached is not None:
            return cached
        target = Path(pattern).expanduser()
        if not target.is_absolute():
            target = self.cwd / target
        try:
            resolved = os.path.normcase(str(target.resolve(strict=False)))
        except (OSError, ValueError, RuntimeError):
            resolved = os.path.normcase(pattern)
        if len(self._pattern_cache) > 1024:
            self._pattern_cache.clear()
        self._pattern_cache[key] = resolved
        return resolved

    def _evaluate_rule(
        self,
        tool: str,
        value: str,
        *,
        exact_only: bool = False,
        resolved_path: Path | None = None,
        shell_prefix_only: bool = False,
        registered: bool = False,
    ) -> tuple[PermissionEffect, str, bool] | None:
        normalized = normalize_tool(tool)
        is_path_tool = normalized in {"read", "read_image", "review_ui", "read_document_image",
                                      "validate_file", "write", "edit", "generate_image", "generate_video"}
        resolved = self._resolved_path(value, resolved_path) if is_path_tool else None
        # 内置凭据文件拒绝排在一切规则之前：同时核对原始路径与解析/解符号链接后的路径。
        candidates = [value]
        if resolved is not None:
            candidates.extend(resolved[0])
        elif normalized in _SECRET_READ_TOOLS and resolved_path is not None:
            secret_resolved = self._resolved_path(str(resolved_path), resolved_path)
            if secret_resolved is not None:
                candidates.extend(secret_resolved[0])
        for candidate in candidates:
            blocked = secret_file_reason(normalized, candidate)
            if blocked is not None:
                return "deny", blocked, False
        deny_only = is_path_tool and resolved is None
        path_values, resolved_normcase = resolved if resolved is not None else ([value.replace("\\", "/")], os.path.normcase(value)) if deny_only else (None, None)
        first_non_deny: Rule | None = None
        for layer in reversed(self.layers):
            for rule in reversed(layer):
                if deny_only and rule.effect != "deny":
                    continue
                if shell_prefix_only and not rule.pattern.removeprefix("=").startswith("["):
                    continue
                if exact_only and not (rule.exact or isinstance(rule.matcher, ExactMatcher)):
                    continue
                if first_non_deny is not None and rule.effect != "deny":
                    continue
                if self._matches_rule(
                    rule, normalized, value,
                    path_values=path_values, resolved_normcase=resolved_normcase,
                ):
                    if rule.effect == "deny":
                        return "deny", f"规则 {rule.source.name}: {rule.tool}({rule.pattern})", False
                    if first_non_deny is None:
                        first_non_deny = rule
        if first_non_deny is not None:
            is_broad = first_non_deny.broad or (
                registered
                and first_non_deny.effect == "allow"
                and (
                    (first_non_deny.matcher is None and first_non_deny.pattern == "*")
                    or (isinstance(first_non_deny.matcher, GlobMatcher) and first_non_deny.matcher.pattern == "*")
                )
            )
            return (
                first_non_deny.effect,
                f"规则 {first_non_deny.source.name}: {first_non_deny.tool}({first_non_deny.pattern})",
                is_broad,
            )
        return None

    def evaluate(
        self,
        tool: str,
        value: str,
        *,
        exact_only: bool = False,
        resolved_path: Path | None = None,
        shell_prefix_only: bool = False,
    ) -> tuple[PermissionEffect, str] | None:
        matched = self._evaluate_rule(
            tool, value, exact_only=exact_only, resolved_path=resolved_path, shell_prefix_only=shell_prefix_only,
        )
        return (matched[0], matched[1]) if matched is not None else None
