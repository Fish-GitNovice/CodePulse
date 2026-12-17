"""Built-in starter catalog and remote `marketplace.json` plugin registry support."""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import json
import os
import re
import zipfile

from codepulse.plugins.installer import (
    PluginInstallError,
    download_bytes,
    install_from_bytes,
    install_from_url,
)
from codepulse.plugins.store import InstalledPlugin, PluginStore

DEFAULT_MARKETPLACE_URL_ENV = "CODEPULSE_PLUGIN_MARKETPLACE_URL"
_VERSION_PART_RE = re.compile(r"\d+")


def parse_version(version: str) -> tuple[int, ...]:
    """Parse semantic/numeric version string (e.g. 'v1.10.2') into a comparable int tuple."""
    nums = tuple(int(part) for part in _VERSION_PART_RE.findall(str(version or "")))
    return nums or (0,)


def is_newer_version(remote: str, local: str) -> bool:
    """Return True when *remote* version is strictly greater than *local* version."""
    r = parse_version(remote)
    l_ver = parse_version(local)
    max_len = max(len(r), len(l_ver))
    r_pad = r + (0,) * (max_len - len(r))
    l_pad = l_ver + (0,) * (max_len - len(l_ver))
    return r_pad > l_pad


def configured_registry_urls(store: PluginStore | None = None) -> tuple[str, ...]:
    """Return all configured remote marketplace.json URLs (env override + user-saved)."""
    urls: list[str] = []
    env_raw = os.environ.get(DEFAULT_MARKETPLACE_URL_ENV, "").strip()
    if env_raw:
        for item in env_raw.split(","):
            cleaned = item.strip()
            if cleaned and cleaned not in urls:
                urls.append(cleaned)
    active_store = store or PluginStore()
    for url in active_store.list_registries():
        if url not in urls:
            urls.append(url)
    return tuple(urls)


@dataclass(frozen=True)
class MarketplaceEntry:
    """One discoverable plugin item shown in the Marketplace tab."""

    id: str
    name: str
    version: str
    description: str
    category: str = "效率工具"
    author: str = "CodePulse"
    capabilities: tuple[str, ...] = ()
    download_url: str = ""
    registry_name: str = "官方精选"
    builtin_bundle: bool = False


# ---- Official zero-code starter plugin bundles (work even offline) --------

_STARTER_BUNDLES: dict[str, dict[str, str]] = {
    "code-review-kit": {
        "plugin.json": json.dumps(
            {
                "id": "code-review-kit",
                "name": "代码审查套件",
                "version": "1.0.0",
                "description": "打包结构化代码审查技能（/pr-review）与专职安全/质量审查子 Agent，装完即用。",
                "author": "CodePulse Official",
                "category": "开发效率",
                "skills": "skills",
                "agents": "agents",
            },
            ensure_ascii=False,
            indent=2,
        ),
        "skills/pr-review/SKILL.md": (
            "---\n"
            "name: pr-review\n"
            "description: 按正确性、边界条件、安全隐患与性能影响进行结构化代码审查。\n"
            "mode: inline\n"
            "---\n"
            "执行代码审查时，严格按以下维度输出结论：\n"
            "1. **阻塞性缺陷（P0）**：逻辑错误、并发竞争、空值崩溃、安全漏洞。\n"
            "2. **边界与健壮性（P1）**：异常吞没、资源泄漏、编码/路径兼容问题。\n"
            "3. **可维护性建议（P2）**：仅列出高价值重构建议，附带精确文件路径与行号。\n"
        ),
        "agents/code-auditor.md": (
            "---\n"
            "name: code-auditor\n"
            "description: 专职代码审查与安全审计子 Agent，只读分析差异并给出高信噪比审查报告。\n"
            "tools:\n"
            "  - read\n"
            "  - find\n"
            "  - search\n"
            "---\n"
            "你是资深代码审计专家。请只基于实际读取到的代码和 diff 给出审查意见，"
            "每一条问题必须附带文件路径、行号、触发条件与最小修复方案。\n"
        ),
    },
    "doc-architect-kit": {
        "plugin.json": json.dumps(
            {
                "id": "doc-architect-kit",
                "name": "架构与文档助手",
                "version": "1.0.0",
                "description": "提供架构设计评审技能（/arch-doc）与技术写作子 Agent，快速产出清晰设计文档。",
                "author": "CodePulse Official",
                "category": "文档与协作",
                "skills": "skills",
                "agents": "agents",
            },
            ensure_ascii=False,
            indent=2,
        ),
        "skills/arch-doc/SKILL.md": (
            "---\n"
            "name: arch-doc\n"
            "description: 基于真实代码库生成包含模块边界、数据流图与风险评估的技术方案文档。\n"
            "mode: inline\n"
            "---\n"
            "编写技术方案或架构文档时，请先阅读关键源码，再按以下结构输出：\n"
            "1. 背景与目标（解决什么问题、非目标边界）\n"
            "2. 模块与数据流（用 Mermaid flowchart 呈现核心调用链）\n"
            "3. 接口契约与数据模型\n"
            "4. 风险、回滚策略与验证清单\n"
        ),
        "agents/tech-writer.md": (
            "---\n"
            "name: tech-writer\n"
            "description: 专职技术文档与变更日志整理子 Agent，只读分析源码后输出简洁可读的说明文档。\n"
            "tools:\n"
            "  - read\n"
            "  - find\n"
            "  - search\n"
            "---\n"
            "你负责将复杂工程实现翻译成清晰、克制、结构化的中文技术文档，避免空话与臆测。\n"
        ),
    },
    "aurora-slate-theme": {
        "plugin.json": json.dumps(
            {
                "id": "aurora-slate-theme",
                "name": "极光青石主题",
                "version": "1.0.0",
                "description": "零代码声明式主题包示例：清冷青灰玻璃质感（浅色/深色自适应），无需任何外部代码。",
                "author": "CodePulse Official",
                "category": "外观与体验",
                "theme": "theme.json",
            },
            ensure_ascii=False,
            indent=2,
        ),
        "theme.json": json.dumps(
            {
                "light": {
                    "page": "#edf4f4",
                    "canvas": "#f2f8f8",
                    "canvas_shell": "#edf4f4",
                    "sidebar": "#e6f0f0",
                    "topbar": "#eff7f7",
                    "window_bar": "#e4eeee",
                    "sheet": "#f5fbfb",
                    "sheet_alt": "#e9f3f3",
                    "field": "#e3efef",
                    "wash": "#e8f2f2",
                    "hover": "#d7e8e8",
                    "selected": "#c6dfdf",
                    "session_selected": "#c4dddd",
                    "sidebar_selected": "#c4dddd",
                    "border": "#bdd4d4",
                    "border_strong": "#9ebcbc",
                    "accent": "#0d9488",
                    "accent_strong": "#0f766e",
                    "accent_soft": "#ccfbf1",
                    "table_bg": "#eaf4f4",
                    "table_header": "#d7eaea",
                    "ink": "#132c2c",
                    "ink_soft": "#345454",
                    "muted": "#537373",
                },
                "dark": {
                    "page": "#0a1719",
                    "canvas": "#0d1d20",
                    "canvas_shell": "#0a1719",
                    "sidebar": "#0c191c",
                    "topbar": "#102226",
                    "window_bar": "#0c1a1d",
                    "sheet": "#13292e",
                    "sheet_alt": "#18333a",
                    "field": "#1a373f",
                    "wash": "#142b30",
                    "hover": "#1e3e46",
                    "selected": "#234a53",
                    "session_selected": "#234a53",
                    "sidebar_selected": "#234a53",
                    "border": "#2d5862",
                    "border_strong": "#3a6e7a",
                    "accent": "#2dd4bf",
                    "accent_strong": "#14b8a6",
                    "accent_soft": "#134e4a",
                    "accent_ink": "#042f2e",
                    "table_bg": "#11262b",
                    "table_header": "#19363d",
                    "ink": "#e6f6f5",
                    "ink_soft": "#bddad8",
                    "muted": "#8fb7b4",
                },
                "wash_alpha": {
                    "hover": 110,
                    "selected": 135,
                    "sheet_alt": 120,
                    "field": 125,
                    "wash": 110,
                },
                "token_alpha": {
                    "user_bg": 130,
                    "table_bg": 130,
                    "table_header": 75,
                    "code_bg": 130,
                },
                "glass_bg_light": "rgba(234,244,244,140)",
                "glass_bg_dark": "rgba(17,38,43,140)",
            },
            ensure_ascii=False,
            indent=2,
        ),
    },
}

BUILTIN_MARKETPLACE_ENTRIES: tuple[MarketplaceEntry, ...] = (
    MarketplaceEntry(
        id="code-review-kit",
        name="代码审查套件",
        version="1.0.0",
        description="打包结构化代码审查技能（/pr-review）与专职安全/质量审查子 Agent，装完即用。",
        category="开发效率",
        author="CodePulse Official",
        capabilities=("1 技能", "1 子 Agent"),
        registry_name="官方精选",
        builtin_bundle=True,
    ),
    MarketplaceEntry(
        id="doc-architect-kit",
        name="架构与文档助手",
        version="1.0.0",
        description="提供架构设计评审技能（/arch-doc）与技术写作子 Agent，快速产出清晰设计文档。",
        category="文档与协作",
        author="CodePulse Official",
        capabilities=("1 技能", "1 子 Agent"),
        registry_name="官方精选",
        builtin_bundle=True,
    ),
    MarketplaceEntry(
        id="aurora-slate-theme",
        name="极光青石主题",
        version="1.0.0",
        description="零代码声明式主题包：清冷青灰玻璃质感（浅色/深色自适应），无需任何外部代码。",
        category="外观与体验",
        author="CodePulse Official",
        capabilities=("主题",),
        registry_name="官方精选",
        builtin_bundle=True,
    ),
)


def build_starter_zip(plugin_id: str) -> bytes:
    """Pack a built-in starter plugin into a standard `.zip` archive."""
    files = _STARTER_BUNDLES.get(plugin_id)
    if files is None:
        raise PluginInstallError(f"未知的官方精选插件：{plugin_id}")
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path, content in files.items():
            zf.writestr(f"{plugin_id}/{rel_path}", content.encode("utf-8"))
    return buf.getvalue()


def parse_marketplace_json(data: bytes, *, registry_url: str = "") -> list[MarketplaceEntry]:
    """Parse a remote `marketplace.json` index document."""
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginInstallError(f"解析市场清单失败：{exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("plugins"), list):
        raise PluginInstallError("市场清单格式无效：需要包含 plugins 数组的 JSON 对象")
    reg_name = str(doc.get("name") or registry_url or "自定义市场").strip()
    entries: list[MarketplaceEntry] = []
    for item in doc["plugins"]:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip().lower()
        name = str(item.get("name") or pid).strip()
        download_url = str(item.get("download_url") or item.get("url") or "").strip()
        if not pid or not download_url:
            continue
        raw_caps = item.get("capabilities") or ()
        caps = tuple(str(c).strip() for c in raw_caps if str(c).strip()) if isinstance(raw_caps, list) else ()
        entries.append(
            MarketplaceEntry(
                id=pid,
                name=name,
                version=str(item.get("version") or "1.0.0").strip(),
                description=str(item.get("description") or "").strip(),
                category=str(item.get("category") or "效率工具").strip() or "效率工具",
                author=str(item.get("author") or "").strip(),
                capabilities=caps,
                download_url=download_url,
                registry_name=reg_name,
                builtin_bundle=False,
            )
        )
    return entries


def fetch_marketplace_index(registry_url: str) -> list[MarketplaceEntry]:
    """Download and parse a remote `marketplace.json` index over safe public HTTP(S)."""
    data = download_bytes(registry_url)
    return parse_marketplace_json(data, registry_url=registry_url)


def fetch_all_registries(
    store: PluginStore | None = None,
) -> tuple[list[MarketplaceEntry], list[tuple[str, str]]]:
    """Fetch every configured remote marketplace registry; isolate per-registry failures."""
    entries: list[MarketplaceEntry] = []
    errors: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for url in configured_registry_urls(store):
        try:
            fetched = fetch_marketplace_index(url)
        except (PluginInstallError, OSError, ValueError) as exc:
            errors.append((url, str(exc)))
            continue
        for entry in fetched:
            if entry.id not in seen_ids:
                entries.append(entry)
                seen_ids.add(entry.id)
    return entries, errors


def install_marketplace_entry(
    entry: MarketplaceEntry,
    store: PluginStore,
    *,
    enable: bool = True,
) -> InstalledPlugin:
    """Install a plugin entry from either a built-in bundle or a remote download URL."""
    if entry.builtin_bundle:
        return install_from_bytes(
            build_starter_zip(entry.id),
            store,
            enable=enable,
            source=f"marketplace:{entry.id}",
        )
    if not entry.download_url:
        raise PluginInstallError(f"插件 {entry.id} 缺少下载地址")
    return install_from_url(entry.download_url, store, enable=enable)
