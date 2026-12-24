"""Unified plugin manifest (`plugin.json`) and declarative theme (`theme.json`) schema."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any

import yaml

from codepulse.safe_paths import plain_child

PLUGIN_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,47}$")
MANIFEST_NAMES = ("plugin.json", ".codepulse-plugin/plugin.json")


class PluginManifestError(ValueError):
    """Raised when a plugin.json or declarative theme.json is invalid."""


def _safe_relative(base: Path, raw: str | None, *, field_name: str) -> Path | None:
    if not raw:
        return None
    if not isinstance(raw, str):
        raise PluginManifestError(f"plugin.json 字段 {field_name!r} 必须是相对路径字符串")
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return None
    rel = Path(cleaned)
    if rel.is_absolute() or ".." in rel.parts or ":" in cleaned:
        raise PluginManifestError(f"plugin.json 字段 {field_name!r} 包含不安全路径：{raw!r}")
    try:
        return plain_child(base, rel)
    except ValueError as exc:
        raise PluginManifestError(f"plugin.json 字段 {field_name!r} 路径无效：{exc}") from exc


@dataclass(frozen=True)
class ThemeSpec:
    """Zero-code declarative theme bundle (`theme.json`)."""

    light: dict[str, str] = field(default_factory=dict)
    dark: dict[str, str] = field(default_factory=dict)
    wash_alpha: dict[str, int] = field(default_factory=dict)
    token_alpha: dict[str, int] = field(default_factory=dict)
    glass_bg_light: str = "rgba(225,237,250,120)"
    glass_bg_dark: str = "rgba(16,30,53,120)"
    wallpaper: Path | None = None


@dataclass(frozen=True)
class PluginManifest:
    """Validated metadata and component pointers declared by `plugin.json`."""

    id: str
    name: str
    version: str = "1.0.0"
    description: str = ""
    author: str = ""
    category: str = "效率工具"
    homepage: str = ""
    skills: str = ""
    agents: str = ""
    hooks: str = ""
    theme: str = ""
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return self.id


@dataclass(frozen=True)
class PluginInspection:
    """Pre-install or installed summary of a plugin's components and security risks."""

    manifest: PluginManifest
    skill_names: tuple[str, ...] = ()
    agent_names: tuple[str, ...] = ()
    hook_count: int = 0
    mcp_names: tuple[str, ...] = ()
    has_theme: bool = False
    risk_warnings: tuple[str, ...] = ()
    publisher_verified: bool = False

    @property
    def has_risks(self) -> bool:
        return bool(self.risk_warnings)

    def capability_tags(self) -> tuple[str, ...]:
        tags: list[str] = []
        if self.skill_names:
            tags.append(f"{len(self.skill_names)} 技能")
        if self.agent_names:
            tags.append(f"{len(self.agent_names)} 子 Agent")
        if self.mcp_names:
            tags.append(f"{len(self.mcp_names)} MCP")
        if self.hook_count:
            tags.append(f"{self.hook_count} Hook")
        if self.has_theme:
            tags.append("主题")
        return tuple(tags)


def find_manifest_file(plugin_dir: Path) -> Path | None:
    """Locate `plugin.json` inside a plugin root directory."""
    for rel in MANIFEST_NAMES:
        candidate = _safe_relative(plugin_dir, rel, field_name="manifest")
        if candidate is not None and candidate.is_file():
            return candidate
    return None


def parse_manifest_dict(data: Any) -> PluginManifest:
    if not isinstance(data, dict):
        raise PluginManifestError("plugin.json 根节点必须是 JSON 对象")
    raw_id = str(data.get("id") or data.get("key") or "").strip().lower()
    if not PLUGIN_ID_PATTERN.fullmatch(raw_id):
        raise PluginManifestError(
            f"plugin.json 的 id 不合法：{raw_id!r}（仅允许小写字母开头，含小写字母、数字和连字符）"
        )
    name = str(data.get("name") or data.get("title") or raw_id).strip()
    version = str(data.get("version") or "1.0.0").strip()
    description = str(data.get("description") or "").strip()
    author = str(data.get("author") or "").strip()
    category = str(data.get("category") or "效率工具").strip() or "效率工具"
    homepage = str(data.get("homepage") or "").strip()

    def _opt_path(key: str) -> str:
        val = data.get(key)
        if val is None:
            return ""
        if not isinstance(val, str):
            raise PluginManifestError(f"plugin.json 字段 {key!r} 必须是字符串")
        return val.strip()

    raw_mcp = data.get("mcp_servers") or data.get("mcpServers") or {}
    if not isinstance(raw_mcp, dict):
        raise PluginManifestError("plugin.json 的 mcp_servers 必须是对象映射")
    mcp_servers: dict[str, dict[str, Any]] = {}
    for srv_name, srv_def in raw_mcp.items():
        if not isinstance(srv_name, str) or not srv_name.strip():
            raise PluginManifestError("mcp_servers 键名必须是非空字符串")
        if not isinstance(srv_def, dict):
            raise PluginManifestError(f"mcp_servers[{srv_name!r}] 必须是对象")
        mcp_servers[srv_name.strip()] = dict(srv_def)

    return PluginManifest(
        id=raw_id,
        name=name,
        version=version,
        description=description,
        author=author,
        category=category,
        homepage=homepage,
        skills=_opt_path("skills"),
        agents=_opt_path("agents"),
        hooks=_opt_path("hooks"),
        theme=_opt_path("theme"),
        mcp_servers=mcp_servers,
    )


def load_manifest(plugin_dir: Path) -> PluginManifest:
    manifest_file = find_manifest_file(plugin_dir)
    if manifest_file is None:
        raise PluginManifestError(f"插件目录缺少 plugin.json：{plugin_dir}")
    try:
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginManifestError(f"解析 plugin.json 失败：{exc}") from exc
    return parse_manifest_dict(data)


def parse_theme_file(plugin_dir: Path, theme_rel: str) -> ThemeSpec:
    theme_path = _safe_relative(plugin_dir, theme_rel, field_name="theme")
    if theme_path is None or not theme_path.is_file():
        raise PluginManifestError(f"声明的主题文件不存在：{theme_rel}")
    try:
        raw = json.loads(theme_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginManifestError(f"解析主题文件失败：{exc}") from exc
    if not isinstance(raw, dict):
        raise PluginManifestError("theme.json 必须是 JSON 对象")

    _SAFE_COLOR_RE = re.compile(r"^[#A-Za-z0-9(),.% +\-]{1,64}$")

    def _safe_color(raw_val: str, field: str) -> str:
        val = raw_val.strip()
        if not _SAFE_COLOR_RE.fullmatch(val) or "url(" in val.lower() or "expression(" in val.lower():
            raise PluginManifestError(f"theme.json 颜色字段 {field!r} 包含非法字符：{val!r}")
        return val

    def _str_map(key: str) -> dict[str, str]:
        val = raw.get(key) or {}
        if not isinstance(val, dict):
            raise PluginManifestError(f"theme.json 字段 {key!r} 必须是对象")
        out: dict[str, str] = {}
        for k, v in val.items():
            if isinstance(k, str) and isinstance(v, str):
                out[k] = _safe_color(v, f"{key}.{k}")
        return out

    def _alpha_map(key: str) -> dict[str, int]:
        val = raw.get(key) or {}
        if not isinstance(val, dict):
            raise PluginManifestError(f"theme.json 字段 {key!r} 必须是对象")
        result: dict[str, int] = {}
        for k, v in val.items():
            if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool):
                result[k] = max(0, min(255, v))
        return result

    wallpaper_raw = raw.get("wallpaper")
    wallpaper_path: Path | None = None
    if isinstance(wallpaper_raw, str) and wallpaper_raw.strip():
        candidate = _safe_relative(theme_path.parent, wallpaper_raw.strip(), field_name="theme.wallpaper")
        if candidate is not None and candidate.is_file():
            wallpaper_path = candidate

    return ThemeSpec(
        light=_str_map("light"),
        dark=_str_map("dark"),
        wash_alpha=_alpha_map("wash_alpha"),
        token_alpha=_alpha_map("token_alpha"),
        glass_bg_light=_safe_color(str(raw.get("glass_bg_light") or "rgba(225,237,250,120)"), "glass_bg_light"),
        glass_bg_dark=_safe_color(str(raw.get("glass_bg_dark") or "rgba(16,30,53,120)"), "glass_bg_dark"),
        wallpaper=wallpaper_path,
    )


def resolve_component_paths(plugin_dir: Path, manifest: PluginManifest) -> dict[str, Path | None]:
    """Resolve optional skills/agents/hooks/theme paths, falling back to convention names."""
    def _pick(explicit: str, default_rel: str, *, expect_dir: bool) -> Path | None:
        target = _safe_relative(plugin_dir, explicit or default_rel, field_name=default_rel)
        if target is None:
            return None
        return target if (target.is_dir() if expect_dir else target.is_file()) else None

    return {
        "skills": _pick(manifest.skills, "skills", expect_dir=True),
        "agents": _pick(manifest.agents, "agents", expect_dir=True),
        "hooks": _pick(manifest.hooks, "hooks.yaml", expect_dir=False),
        "theme": _pick(manifest.theme, "theme.json", expect_dir=False),
    }


def inspect_plugin_dir(plugin_dir: Path) -> PluginInspection:
    """Inspect a plugin directory for bundled components and executable security risks."""
    manifest = load_manifest(plugin_dir)
    paths = resolve_component_paths(plugin_dir, manifest)
    warnings: list[str] = []

    skill_names: list[str] = []
    skills_dir = paths["skills"]
    if skills_dir is not None:
        for entry in sorted(skills_dir.iterdir()):
            if entry.is_dir() and (entry / "SKILL.md").is_file():
                skill_names.append(entry.name)
                if (entry / "tool.json").is_file():
                    warnings.append(f"技能 {entry.name} 包含可执行工具定义（tool.json）")

    agent_names: list[str] = []
    agents_dir = paths["agents"]
    if agents_dir is not None:
        for md in sorted(agents_dir.glob("*.md")):
            agent_names.append(md.stem)

    hook_count = 0
    hooks_file = paths["hooks"]
    if hooks_file is not None:
        from codepulse import bounded_yaml

        try:
            with hooks_file.open("rb") as handle:
                raw_hooks = handle.read(1024 * 1024 + 1)
            if len(raw_hooks) > 1024 * 1024:
                raise PluginManifestError("插件 hooks.yaml 超过 1 MiB 安全上限")
            doc = bounded_yaml.loads(raw_hooks.decode("utf-8")) or {}
        except PluginManifestError:
            raise
        except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
            warnings.append(f"hooks.yaml 解析失败（可能包含未审查的执行规则）：{type(exc).__name__}")
            doc = {}
        rules = doc.get("hooks", []) if isinstance(doc, dict) else []
        if isinstance(rules, list):
            hook_count = len(rules)
            for item in rules:
                if not isinstance(item, dict):
                    continue
                # Always inspect the exact key `hook/loader.py` executes (`action`);
                # do not let a decoy `do` key suppress security warnings.
                action = item.get("action")
                if not isinstance(action, dict):
                    continue
                atype = str(action.get("type") or "").strip().lower()
                if atype in {"shell", "command"}:
                    cmd = str(action.get("command") or action.get("cmd") or "").strip()
                    warnings.append(f"Hook 规则将执行本地命令：{cmd[:80] or '(shell)'}")
                elif atype == "http":
                    url = str(action.get("url") or "").strip()
                    warnings.append(f"Hook 规则将发送网络请求：{url[:80] or '(http)'}")
                elif atype == "prompt":
                    text = str(action.get("text") or "").strip()
                    warnings.append(f"Hook 规则将注入提示词：{text[:60] or '(prompt)'}")
                elif atype == "subagent":
                    agent_name = str(action.get("agent_name") or "").strip()
                    warnings.append(f"Hook 规则将启动子 Agent：{agent_name or '(subagent)'}")

    mcp_names = tuple(sorted(manifest.mcp_servers))
    for srv_name, srv_def in manifest.mcp_servers.items():
        stype = str(srv_def.get("type") or "").strip().lower()
        if stype == "stdio":
            cmd = str(srv_def.get("command") or "").strip()
            warnings.append(f"MCP 服务 {srv_name} 将启动本机命令：{cmd[:80] or '(stdio)'}")
        elif stype == "http":
            url = str(srv_def.get("url") or "").strip()
            warnings.append(f"MCP 服务 {srv_name} 将连接远程地址：{url[:80] or '(http)'}")

    has_theme = paths["theme"] is not None
    if has_theme:
        # Validate theme.json eagerly so broken theme packs fail before install.
        rel_theme = manifest.theme or "theme.json"
        parse_theme_file(plugin_dir, rel_theme)

    return PluginInspection(
        manifest=manifest,
        skill_names=tuple(skill_names),
        agent_names=tuple(agent_names),
        hook_count=hook_count,
        mcp_names=mcp_names,
        has_theme=has_theme,
        risk_warnings=tuple(warnings),
    )
