"""WebEngine-hosted CodePulse preferences window backed by ``settings_panel.html``."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from functools import lru_cache
import hashlib
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from codepulse.http_redirects import open_authenticated

# Patchable re-exports consumed by extracted SettingsWebBridge mixins via `_dsw()`.
urlopen = open_authenticated

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices  # noqa: F401
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QMessageBox,
    QWidget,
)
from shiboken6 import isValid

from codepulse.child_env import is_credential
from codepulse.config import (
    ConfigError,
    ProviderConfig,
    magpie_overlay_path,
    project_config_path,
    save_providers,  # noqa: F401
    user_config_path,
)
from codepulse.desktop.chat.desktop_model_selection import (
    load_disabled_provider_ids,
    provider_group_id,
    save_disabled_provider_ids,
)
from codepulse.desktop.desktop_tools import BUILTIN_TOOLS, tool_label
from codepulse.desktop.settings.desktop_mcp import (
    mcp_server_rows,
    probe_mcp_server,  # noqa: F401
)
from codepulse.secret_guard import redact
from codepulse.desktop.settings.desktop_model_icons import provider_icon_name
from codepulse.desktop.settings.desktop_models import CAPABILITY_LABELS
from codepulse.desktop.settings.desktop_provider_editor import (
    TOKEN_PRESETS_INPUT,
    TOKEN_PRESETS_OUTPUT,
    preset_label,
)
from codepulse.desktop.settings.desktop_tools_settings import (
    CAPABILITIES as TOOL_CAPABILITIES,
    TOOL_DESCRIPTIONS,
    TOOL_GROUPS,
    TOOL_TITLES,
)
from codepulse.desktop.shell.desktop_shortcuts import (
    CUSTOMIZABLE_SHORTCUTS,
    apply_window_shortcuts,
    load_custom_shortcuts,
    save_custom_shortcuts,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.font_catalog import CHAT_FONT_CHOICES
from codepulse.llm.catalog import list_provider_models  # noqa: F401
from codepulse.llm.probe import probe_provider  # noqa: F401
from codepulse.mcp import trust as mcp_trust
from codepulse.mcp.catalog_cache import load_cached_tools, resolve_catalog_path
from codepulse.media import comfyui_presets
from codepulse.media.comfyui_video import save_video_config, video_config_path  # noqa: F401
from codepulse.media.image_generation import (
    MappingSnapshot,
    image_config_path,
    read_mapping,
    save_image_config,  # noqa: F401
)
from codepulse.preferences import (
    APPEARANCE_BOUNDS,
    TERMINAL_SCROLLBACK_CHOICES,
    Preferences,
    appearance_value,
)
from codepulse.provider_catalog import (
    PROVIDERS,
    grouped_provider_keys,
    model_selector_labels,
    resolve_capabilities,
    resolve_model,
    resolve_provider,
    suggested_models,
)
from codepulse.reasoning import (
    REASONING_LEVELS,
    REASONING_TITLES,
    _inferred_reasoning_options,
)

_LOG = logging.getLogger(__name__)

SETTINGS_WEB_DIR = Path(__file__).resolve().with_name("web")
SETTINGS_HTML_PATH = SETTINGS_WEB_DIR / "shell.html"
ASSETS_DIR = Path(__file__).resolve().parents[2] / "assets"
ASSETS_FONTS_DIR = ASSETS_DIR / "fonts"
_KEY_CHARSET = re.compile(r"[\x21-\x7E]+")
_SECRET_QUERY_RE = re.compile(r"([?&][^=]*(?:key|token|secret|auth)=)([^&]+)", re.IGNORECASE)
_SECRET_KV_KEY_RE = re.compile(
    r"(?:^|[_-])(?:key|apikey|token|secret|auth|authorization|pass|password|passwd|cookie|credential|signature|bearer)(?:$|[_-])",
    re.IGNORECASE,
)
_SECRET_VAL_PREFIXES = ("sk-", "ak-", "pk-", "tvly-", "ghp_", "gho_", "ghu_", "ghs_", "github_pat_", "xox", "Bearer ", "Basic ")

WEB_CATEGORY_IDS: tuple[str, ...] = (
    "general",
    "appearance",
    "shortcuts",
    "memory",
    "models",
    "tools",
    "mcp",
    "permissions",
    "system",
    "account",
)

DEFAULT_SHORTCUTS: tuple[dict[str, Any], ...] = CUSTOMIZABLE_SHORTCUTS

_HTML_CACHE: str | None = None
_SETTINGS_PROFILE_ATTR = "_codepulse_settings_web_profile"


def web_settings_available() -> bool:
    """Return True when QtWebEngineWidgets + QtWebChannel can be imported."""
    try:
        from PySide6.QtWebChannel import QWebChannel  # noqa: F401
        from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: F401
    except Exception:
        return False
    return True


def _load_html_template() -> str:
    global _HTML_CACHE
    if _HTML_CACHE is None:
        shell = (SETTINGS_WEB_DIR / "shell.html").read_text(encoding="utf-8")
        css = (SETTINGS_WEB_DIR / "styles.css").read_text(encoding="utf-8").removesuffix("\n")
        js = "\n".join(
            part.read_text(encoding="utf-8").removesuffix("\n")
            for part in sorted(SETTINGS_WEB_DIR.glob("*.js"))
        )
        _HTML_CACHE = (
            shell
            .replace("/* __SETTINGS_PANEL_CSS__ */", css, 1)
            .replace("/* __SETTINGS_PANEL_JS__ */", js, 1)
        )
    return _HTML_CACHE


def _safe_inline_json(data: Any) -> str:
    raw = json.dumps(data, ensure_ascii=False)
    return (
        raw.replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _bundled_fonts_css() -> str:
    """Point optical font families to CodePulse's bundled TTF assets when present."""
    rules: list[str] = []
    if (ASSETS_FONTS_DIR / "Inter-Variable.ttf").is_file():
        rules.append(
            "@font-face { font-family: 'Inter'; "
            "src: url('Inter-Variable.ttf') format('truetype'), local('Inter'); "
            "font-style: normal; font-weight: 100 900; }"
        )
    if (ASSETS_FONTS_DIR / "Inter-Italic-Variable.ttf").is_file():
        rules.append(
            "@font-face { font-family: 'Inter'; "
            "src: url('Inter-Italic-Variable.ttf') format('truetype'), local('Inter Italic'); "
            "font-style: italic; font-weight: 100 900; }"
        )
    if (ASSETS_FONTS_DIR / "GoogleSansCode-Variable.ttf").is_file():
        rules.append(
            "@font-face { font-family: 'Google Sans Code'; "
            "src: url('GoogleSansCode-Variable.ttf') format('truetype'), local('Google Sans Code'); "
            "font-weight: 100 900; }"
        )
    if not rules:
        return ""
    return "<style id=\"codepulse-bundled-fonts\">\n" + "\n".join(rules) + "\n</style>"


def render_settings_html(initial_state: dict[str, Any], resolved_theme: str) -> str:
    """Hydrate ``settings_panel.html`` with real initial state, theme, and Qt bridge."""
    html = _load_html_template()
    # Authorize only the bundled scripts. Never apply a nonce to hydrated state.
    nonce = secrets.token_urlsafe(24)
    policy = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
        "font-src file:; img-src data:; base-uri 'none'; form-action 'none'; object-src 'none'"
    )
    html = html.replace('<head>', f'<head>\n<meta http-equiv="Content-Security-Policy" content="{policy}">', 1)
    html = html.replace('<script>', f'<script nonce="{nonce}">', 1)
    theme_attr = "dark" if resolved_theme == "dark" else "light"
    html = html.replace(
        '<html lang="zh-CN" data-theme="dark">',
        f'<html lang="zh-CN" data-theme="{theme_attr}" data-embedded="1">',
        1,
    )
    inject = (
        f"{_bundled_fonts_css()}\n"
        f'<script nonce="{nonce}" src="qrc:///qtwebchannel/qwebchannel.js"></script>\n'
        f'<script nonce="{nonce}">window.__CP_INITIAL_STATE__ = {_safe_inline_json(initial_state)};</script>\n'
        "</head>"
    )
    return html.replace("</head>", inject, 1)


def _settings_profile():
    """Reuse one off-the-record QWebEngineProfile across settings window openings."""
    from PySide6.QtWebEngineCore import QWebEngineProfile

    app = QApplication.instance()
    if app is not None:
        existing = getattr(app, _SETTINGS_PROFILE_ATTR, None)
        if existing is not None and isValid(existing):
            return existing
        profile = QWebEngineProfile(app)
        setattr(app, _SETTINGS_PROFILE_ATTR, profile)
    else:
        profile = QWebEngineProfile()
    cache_enum = getattr(QWebEngineProfile, "HttpCacheType", None)
    if cache_enum is not None and hasattr(cache_enum, "MemoryHttpCache"):
        profile.setHttpCacheType(cache_enum.MemoryHttpCache)
    cookies_enum = getattr(QWebEngineProfile, "PersistentCookiesPolicy", None)
    if cookies_enum is not None and hasattr(cookies_enum, "NoPersistentCookies"):
        profile.setPersistentCookiesPolicy(cookies_enum.NoPersistentCookies)
    return profile


def _mask_api_key(key: str) -> str:
    clean = str(key or "").strip()
    if not clean:
        return ""
    if clean.startswith("${") and clean.endswith("}"):
        return clean
    if re.fullmatch(r"\$[A-Za-z_][A-Za-z0-9_]*", clean):
        return clean
    if "••••" in clean:
        return clean
    if len(clean) <= 8:
        return "••••••••"
    prefix = clean[:3] if clean.startswith(("sk-", "ak-", "pk-")) else ""
    return f"{prefix}••••••••{clean[-4:]}"


def _mask_secret_url(url: str) -> str:
    clean = str(url or "")
    if not clean:
        return ""
    try:
        parts = urlsplit(clean)
        if parts.username or parts.password:
            host = parts.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            netloc = f"{host}:{parts.port}" if parts.port is not None else host
            clean = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except ValueError:
        pass
    return _SECRET_QUERY_RE.sub(
        lambda m: f"{m.group(1)}••••••••{m.group(2)[-4:] if len(m.group(2)) > 6 else ''}",
        clean,
    )


def _confirm_settings_access(parent, title: str, detail: str) -> bool:
    # Keep all potentially untrusted names and commands plain in the native dialog.
    text = re.sub(r'[\x00-\x09\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]',
                  '�', detail).replace('<', '＜').replace('>', '＞')
    answer = QMessageBox.question(parent, title, text,
                                  QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                  QMessageBox.StandardButton.No)
    return answer == QMessageBox.StandardButton.Yes


def _mcp_display_command(kind: str, cmd: str) -> str:
    if kind == "http":
        return _mask_secret_url(cmd)
    # An incomplete command cannot be replayed safely. Keep it on the Python side.
    if redact(cmd)[1] or re.search(r"(?i)(?:^|\s)--?(?:api[-_]?key|password|secret|token|auth)(?:[=\s]|$)", cmd):
        return "••••••••"
    return _mask_secret_url(cmd)


def _is_secret_kv_entry(key: str, value: str, *, kind: str = "stdio") -> bool:
    clean_val = str(value or "").strip()
    if not clean_val:
        return False
    if clean_val.startswith("${") and clean_val.endswith("}"):
        return False
    if is_credential(key) or _SECRET_KV_KEY_RE.search(key):
        return True
    if kind == "http" and key.strip().lower() in {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "api-key"}:
        return True
    if any(clean_val.startswith(prefix) for prefix in _SECRET_VAL_PREFIXES):
        return True
    return False


def _mask_kv_text(kv_text: str, *, kind: str = "stdio") -> tuple[str, bool]:
    """Mask secret values in ``KEY=VALUE`` lines while preserving ``${ENV_VAR}`` placeholders."""
    masked_lines: list[str] = []
    has_secret = False
    for raw_line in str(kv_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "=" not in line:
            masked_lines.append(line)
            continue
        key, val = line.split("=", 1)
        key_clean = key.strip()
        val_clean = val.strip()
        if _is_secret_kv_entry(key_clean, val_clean, kind=kind):
            has_secret = True
            if "••••" in val_clean:
                masked_val = val_clean
            elif val_clean.lower().startswith("bearer "):
                token = val_clean[7:].strip()
                masked_val = f"Bearer {_mask_api_key(token)}"
            else:
                masked_val = _mask_api_key(val_clean)
            masked_lines.append(f"{key_clean}={masked_val}")
        else:
            masked_lines.append(f"{key_clean}={val_clean}")
    return "\n".join(masked_lines), has_secret


def sanitize_snapshot_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Server-side redaction for exported settings snapshots (providers, MCP cmd/kv, ComfyUI, proxy)."""
    sanitized = deepcopy(data)
    if isinstance(sanitized.get("proxy"), str) and sanitized["proxy"]:
        masked_proxy = _mask_secret_url(sanitized["proxy"])
        if masked_proxy != sanitized["proxy"]:
            sanitized["proxyRedacted"] = True
        sanitized["proxy"] = masked_proxy
    if isinstance(sanitized.get("providers"), list):
        for prov in sanitized["providers"]:
            if isinstance(prov, dict) and prov.get("apiKey"):
                prov["apiKey"] = _mask_api_key(str(prov["apiKey"]))
    if isinstance(sanitized.get("mcp"), list):
        cleaned_mcp = []
        for entry in sanitized["mcp"]:
            if not isinstance(entry, dict):
                continue
            item = {k: v for k, v in entry.items() if k not in {"testing", "kvMasked", "hasSecretKv"}}
            kind = str(item.get("type") or "stdio")
            if isinstance(item.get("cmd"), str):
                item["cmd"] = _mask_secret_url(item["cmd"])
            if isinstance(item.get("kv"), str) and item["kv"]:
                item["kv"], _ = _mask_kv_text(item["kv"], kind=kind)
            cleaned_mcp.append(item)
        sanitized["mcp"] = cleaned_mcp
    if isinstance(sanitized.get("comfyui"), dict):
        for field in ("rawUrl", "imageUrl", "videoUrl"):
            val = sanitized["comfyui"].get(field)
            if isinstance(val, str) and val:
                sanitized["comfyui"][field] = _mask_secret_url(val)
    return sanitized


def sanitize_snapshot_json(json_text: str) -> str:
    """Parse and sanitize a JSON snapshot string before writing to disk."""
    parsed = json.loads(str(json_text))
    if not isinstance(parsed, dict):
        raise ValueError("快照内容必须是 JSON 对象")
    return json.dumps(sanitize_snapshot_dict(parsed), ensure_ascii=False, indent=2)


def _host_display_url(url: str) -> str:
    clean = str(url or "").strip()
    if not clean:
        return ""
    stripped = re.sub(r"^https?://", "", clean, flags=re.IGNORECASE).rstrip("/")
    return stripped or clean


def _is_local_or_lan_host(host: str) -> bool:
    clean = str(host or "").strip().lower().strip("[]")
    if not clean:
        return False
    if clean in {"localhost", "127.0.0.1", "::1"} or clean.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(clean)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return False


def _normalize_comfy_url(raw: str) -> str:
    """Normalize ComfyUI URL while preserving protocol and subpath; local/LAN bare hosts default to http://."""
    clean = str(raw or "").strip().rstrip("/")
    if not clean:
        return ""
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", clean):
        return clean
    probe = urlsplit(f"http://{clean}")
    scheme = "http" if _is_local_or_lan_host(probe.hostname or "") else "https"
    return f"{scheme}://{clean}"


def _parse_tool_count(badge_summary: str) -> int:
    match = re.search(r"(\d+)\s*个工具", str(badge_summary or ""))
    return int(match.group(1)) if match else 0


def _infer_protocol(url: str, name: str) -> str:
    hay = f"{url} {name}".lower()
    if "anthropic" in hay:
        return "anthropic"
    return "openai-compat"


def _slugify_provider_id(name: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9._-]+", "-", str(name or "").strip().lower()).strip("._-")
    if not base or not base[0].isalpha():
        base = "custom" if not base else f"p-{base}"
    candidate = base
    n = 2
    while candidate in taken:
        candidate = f"{base}-{n}"
        n += 1
    taken.add(candidate)
    return candidate


def _clean_credential_text(text: str) -> str:
    return str(text or "").strip()


@lru_cache(maxsize=64)
def _load_provider_icon_svg(icon_name: str) -> str:
    """Read bundled SVG logo for a provider preset (inline-ready, sized to 16px)."""
    rel = provider_icon_name(icon_name)
    svg_path = ASSETS_DIR / f"{rel}.svg"
    if not svg_path.is_file():
        return ""
    try:
        raw = svg_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    # Strip XML declaration / comments and ensure consistent 16x16 display
    raw = re.sub(r"<\?xml[^>]*\?>", "", raw).strip()
    raw = re.sub(r"<!--[\s\S]*?-->", "", raw).strip()
    raw = re.sub(r"<svg\b([^>]*)>", lambda m: _normalize_svg_tag(m.group(1)), raw, count=1)
    return raw


def _normalize_svg_tag(attrs: str) -> str:
    cleaned = re.sub(r'\s+(?:width|height)="[^"]*"', "", attrs)
    return f'<svg width="16" height="16"{cleaned}>'


def _model_detail_text(provider_key: str, model_id: str) -> str:
    preset = resolve_model(provider_key, model_id)
    if preset is None:
        return "该模型没有内置元数据，能力按协议默认值推断。"
    names = [title for key, title in CAPABILITY_LABELS if key in preset.capabilities]
    if names:
        return "内置能力：" + "、".join(names)
    return "内置元数据没有声明能力，按协议默认值推断。"


def _model_meta_dict(provider_key: str, protocol: str, model_id: str) -> dict[str, Any]:
    preset = resolve_model(provider_key, model_id)
    caps = resolve_capabilities(protocol, provider=provider_key, model=model_id)
    default_label = model_selector_labels(provider_key, model_id)[1]
    inferred_reasoning = bool(_inferred_reasoning_options(
        ProviderConfig(name="", protocol=protocol, api_key="x", model=model_id, provider=provider_key)  # type: ignore[arg-type]
    ))
    return {
        "id": model_id,
        "defaultLabel": default_label,
        "contextWindow": "" if (preset is None or preset.context_window is None) else str(preset.context_window),
        "maxOutputTokens": "" if (preset is None or preset.max_output_tokens is None) else str(preset.max_output_tokens),
        "capabilities": sorted(caps),
        "vision": "vision" in caps,
        "thinking": "thinking" in caps,
        "reasoningInferred": inferred_reasoning,
        "detailText": _model_detail_text(provider_key, model_id),
    }


def _build_provider_catalog_payload() -> dict[str, Any]:
    groups_out: list[dict[str, Any]] = []
    for _group_id, group_title, keys in grouped_provider_keys():
        items_out: list[dict[str, Any]] = []
        for key in keys:
            preset = PROVIDERS[key]
            env_name = str(preset.api_key_env or "")
            env_set = bool(env_name and os.environ.get(env_name, "").strip())
            suggested = list(suggested_models(key))
            items_out.append({
                "key": preset.key,
                "label": preset.label,
                "protocol": preset.protocol,
                "baseUrl": preset.base_url or "",
                "apiKeyEnv": env_name,
                "apiKeyEnvSet": env_set,
                "apiKeyRequired": bool(preset.api_key_required),
                "endpointMode": preset.endpoint_mode,
                "modelInputMode": preset.model_input_mode,
                "showCapabilities": bool(preset.show_capabilities_in_form),
                "advancedMode": preset.advanced_config_mode,
                "iconSvg": _load_provider_icon_svg(preset.icon),
                "suggestedModels": [
                    _model_meta_dict(preset.key, preset.protocol, m) for m in suggested
                ],
            })
        groups_out.append({"label": group_title, "items": items_out})
    return {
        "groups": groups_out,
        "protocols": [
            ["OpenAI Chat Completions", "openai-compat"],
            ["OpenAI Responses", "openai"],
            ["Anthropic Messages", "anthropic"],
        ],
        "reasoningLevels": [
            [level, REASONING_TITLES.get(level, level)] for level in REASONING_LEVELS
        ],
        "inputTokenPresets": [[v, preset_label(v)] for v in TOKEN_PRESETS_INPUT],
        "outputTokenPresets": [[v, preset_label(v)] for v in TOKEN_PRESETS_OUTPUT],
    }


def _quota_configs(window: Any, groups: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """Use the selected model for its account, otherwise the first configured model."""
    providers = getattr(window, "providers", ())
    index = getattr(window, "provider_index", -1)
    current = providers[index] if providers and isinstance(index, int) and 0 <= index < len(providers) else None
    result = {}
    for group in groups:
        entries = list(group.get("items") or ())
        if entries:
            if current is not None:
                entries.sort(key=lambda item: item != current)
            result[str(group["id"])] = entries
    return result


from codepulse.desktop.settings.desktop_settings_bridge_comfyui_mcp import ComfyUIMcpPolicyBridgeMixin
from codepulse.desktop.settings.desktop_settings_bridge_providers import ProvidersBridgeMixin
from codepulse.desktop.settings.desktop_settings_bridge_quota import QuotaBridgeMixin
from codepulse.desktop.settings.desktop_settings_bridge_snapshot import SnapshotAccountBridgeMixin


class SettingsWebBridge(
    QuotaBridgeMixin,
    ProvidersBridgeMixin,
    ComfyUIMcpPolicyBridgeMixin,
    SnapshotAccountBridgeMixin,
    QObject,
):
    """Qt WebChannel bridge exposing real CodePulse settings operations to JS."""

    externalStateSync = Signal(str)
    reopenSync = Signal(str)
    reopenReset = Signal()
    reopenSettled = Signal()
    pageReady = Signal()
    categoryRequested = Signal(str)
    providerProbeDone = Signal(str, bool, int, str)
    providerModelsFetched = Signal(str, bool, str, str)
    providerQuotaDone = Signal(str, str)
    mcpProbeDone = Signal(str, bool, int, int, str)
    mcpToolsRefreshed = Signal(str, str)
    comfyuiProbeDone = Signal(str, bool, int, str, str)
    stateError = Signal(str)
    stateToast = Signal(str, str)
    accountStateChanged = Signal(str)

    def __init__(self, builder, dialog, web_view, parent=None):
        super().__init__(parent or dialog)
        self._builder = builder
        self._dialog = dialog
        self._web_view = web_view
        self._window = builder.app_window
        from codepulse.desktop.plugins.builtin_quota import quota_dialogs
        self._open_quota_dialogs = quota_dialogs(self._window)
        self._preferences: Preferences = replace(self._window.preferences)
        self._provider_groups: list[dict[str, Any]] = []
        self._provider_versions: dict[Path, str | None] = {}
        self._provider_latencies: dict[str, int] = {}
        self._state_lock = threading.Lock()
        self._mcp_probes = ThreadPoolExecutor(max_workers=4, thread_name_prefix="settings-mcp-probe")
        self._active_probes: set[asyncio.Task[Any]] = set()
        self._alive = True
        self._js_ready = False
        self._pending_category: str | None = None
        self._pending_reopen: str | None = None
        self._lifecycle_seq = 0
        self._reopen_timer = QTimer(self)
        self._reopen_timer.setSingleShot(True)
        self._reopen_timer.timeout.connect(self.reopenSettled)
        self._pending_external_patch: dict[str, Any] = {}
        self._last_state_json: str | None = None
        self._last_pref_apply_meta: dict[str, Any] = {}
        self._provider_dialog: QWidget | None = None

    def _reject_provider_dialog(self) -> None:
        dlg = self._provider_dialog
        self._provider_dialog = None
        if dlg is not None and isValid(dlg):
            try:
                dlg.reject()
            except RuntimeError:
                pass

    def _get_provider_latency(self, group_id: str) -> int | None:
        with self._state_lock:
            return self._provider_latencies.get(group_id)

    def _emit_if_alive(self, signal: Any, *args: Any) -> None:
        with self._state_lock:
            if not self._alive or not isValid(self):
                return
            try:
                signal.emit(*args)
            except RuntimeError:
                pass

    def shutdown(self) -> None:
        with self._state_lock:
            self._alive = False
            # Each running probe owns its thread's event loop until it unregisters.
            for task in self._active_probes:
                task.get_loop().call_soon_threadsafe(task.cancel)
        self._mcp_probes.shutdown(wait=False, cancel_futures=True)
        if isValid(self._window):
            reveal = getattr(self._window, "_theme_reveal", None)
            if reveal is not None and isValid(reveal) and hasattr(reveal, "begin_animation"):
                reveal.begin_animation()
        self._reject_provider_dialog()

    def _set_web_lifecycle(self, *, active: bool) -> None:
        """Freeze cached hidden settings WebView so blur/spinners stay idle when closed."""
        view = self._web_view
        if view is None or not isValid(view):
            return
        try:
            page = view.page()
        except RuntimeError:
            return
        if page is None or not isValid(page):
            return
        dialog = getattr(self, "_dialog", None)
        if not active and dialog is not None and isValid(dialog) and dialog.isVisible():
            return
        try:
            # QtWebEngine silently ignores Frozen while the child view/page still reports visible.
            if hasattr(view, "isHidden") and hasattr(view, "show") and hasattr(view, "hide"):
                if active and view.isHidden():
                    view.show()
                elif not active and not view.isHidden():
                    view.hide()
            from PySide6.QtWebEngineCore import QWebEnginePage

            state_enum = getattr(QWebEnginePage, "LifecycleState", None)
            if state_enum is None or not hasattr(page, "setLifecycleState"):
                return
            target = state_enum.Active if active else state_enum.Frozen
            if page.lifecycleState() != target:
                page.setLifecycleState(target)
        except Exception:
            _LOG.debug("切换设置页生命周期状态失败", exc_info=True)

    def freeze_if_hidden(self) -> None:
        """Freeze the cached settings page immediately if its dialog window is hidden."""
        if not self._alive:
            return
        dialog = getattr(self, "_dialog", None)
        if dialog is not None and isValid(dialog) and dialog.isVisible():
            return
        self._set_web_lifecycle(active=False)

    def suspend(self) -> None:
        """Close the window while keeping the page alive for the next open."""
        self._lifecycle_seq += 1
        if self.reopen_pending:
            # 上一次同步尚未提交就关窗，下次不能把它当成已显示的状态。
            self._last_state_json = None
        self._reopen_timer.stop()
        self._pending_reopen = None
        expected_seq = self._lifecycle_seq
        self._pending_category = None
        self._pending_external_patch.clear()
        self._reject_provider_dialog()
        if isValid(self._window):
            reveal = getattr(self._window, "_theme_reveal", None)
            if reveal is not None and isValid(reveal) and hasattr(reveal, "begin_animation"):
                reveal.begin_animation()
        # 隐藏前向 WebView 补发 Leave 事件，清除关闭按钮 (#btnClose) 残留的红色 :hover 态，
        # 避免下次打开设置时右上角叉号闪一下红底再淡出。
        if self._web_view is not None and isValid(self._web_view):
            try:
                QApplication.sendEvent(self._web_view, QEvent(QEvent.Type.Leave))
                proxy = self._web_view.focusProxy()
                if proxy is not None and isValid(proxy):
                    QApplication.sendEvent(proxy, QEvent(QEvent.Type.Leave))
            except RuntimeError:
                pass
        # 隐藏页趁闲把上一轮残留的瞬态界面（搜索词、弹层、抽屉、滚动位置）清掉、
        # 回到干净的通用页：下次打开直接是干净默认视图，不再先闪旧内容再整页 swap。
        if self._alive and self._js_ready:
            self.reopenReset.emit()
            # 等 reset 脚本落定后再冻结 Chromium，既避免残留动画/blur 后台空转，也不打断重置。
            QTimer.singleShot(
                180,
                self,
                lambda seq=expected_seq: self.freeze_if_hidden()
                if self._lifecycle_seq == seq else None,
            )
        else:
            self.freeze_if_hidden()

    def prepare_reopen(self) -> None:
        """Reset per-open transient state on a cached page before showing it again."""
        self._lifecycle_seq += 1
        self._set_web_lifecycle(active=True)
        self._preferences = replace(self._window.preferences)
        self._provider_groups = []
        self._provider_versions.clear()
        with self._state_lock:
            self._provider_latencies = {}
        self._pending_category = None
        self._pending_reopen = None
        self._pending_external_patch.clear()
        self._reject_provider_dialog()

    @staticmethod
    def _reopen_signature(state, category):
        # 检查时间每秒变化，只有依赖的实际检测结果参与整页刷新判断。
        tools = state["toolsCatalog"]
        deps = {k: v for k, v in tools["dependencies"].items() if k != "checked"}
        snapshot = {**state, "toolsCatalog": {**tools, "dependencies": deps}}
        return json.dumps({"state": snapshot, "category": category}, ensure_ascii=False)

    @property
    def reopen_pending(self) -> bool:
        return self._pending_reopen is not None or self._reopen_timer.isActive()

    def _send_reopen(self, raw: str) -> None:
        # 让可见的 WebView 正常提交新帧，回执丢失也不阻塞界面。
        self._reopen_timer.start(80)
        self.reopenSync.emit(raw)

    def sync_full_state(self, category: str | None = None) -> bool:
        """Push the latest state into an already-loaded page for a reopened window.

        仅整页刷新时等待异步回执。检查时间单独更新，不触发重排。
        """
        self._preferences = replace(self._window.preferences)
        state = self.build_initial_state()
        category = str(category or "general")
        signature = self._reopen_signature(state, category)
        if self._alive and self._js_ready and signature == self._last_state_json:
            checked = state["toolsCatalog"]["dependencies"]["checked"]
            self._emit_or_queue_external_patch({"dependencyChecked": checked})
            return False
        self._last_state_json = signature
        raw = json.dumps({"state": state, "category": category, "seq": self._lifecycle_seq}, ensure_ascii=False)
        self._pending_external_patch.clear()
        if self._alive and self._js_ready:
            self._send_reopen(raw)
            return True
        self._pending_reopen = raw
        return True

    def mark_initial_sync(self, state, category: str = "general") -> None:
        """记录建页时渲染进 HTML 的初始状态，供重开时比对跳过重复同步。"""
        try:
            self._last_state_json = self._reopen_signature(state, str(category or "general"))
        except (TypeError, ValueError):
            self._last_state_json = None

    def request_category(self, category_id: str) -> None:
        if self._js_ready:
            self.categoryRequested.emit(category_id)
        else:
            self._pending_category = category_id

    @Slot()
    def notifyReady(self) -> None:
        self._js_ready = True
        pending_reopen = self._pending_reopen
        self._pending_reopen = None
        if pending_reopen:
            self._send_reopen(pending_reopen)
        self.pageReady.emit()
        if self._pending_category:
            cat = self._pending_category
            self._pending_category = None
            self.categoryRequested.emit(cat)
        pending_patch = self._pending_external_patch
        self._pending_external_patch = {}
        if pending_patch:
            self.externalStateSync.emit(json.dumps(pending_patch, ensure_ascii=False))

    def _emit_or_queue_external_patch(self, patch: dict[str, Any]) -> None:
        if self._js_ready:
            self.externalStateSync.emit(json.dumps(patch, ensure_ascii=False))
        else:
            self._pending_external_patch.update(patch)

    @Slot(int)
    def notifyReopenSettled(self, seq: int) -> None:
        """快速关闭重开时忽略上次页面的迟到回执。"""
        if self._alive and seq == self._lifecycle_seq and self._reopen_timer.isActive():
            self._reopen_timer.stop()
            self.reopenSettled.emit()

    @Slot()
    def notifyThemeRevealReady(self) -> None:
        """Web View Transition 截帧就绪后唤醒宿主主窗口的扩散动画，保持同帧起步。"""
        if not self._alive or not isValid(self._window):
            return
        reveal = getattr(self._window, "_theme_reveal", None)
        if reveal is not None and isValid(reveal) and hasattr(reveal, "begin_animation"):
            reveal.begin_animation()

    # ── State Serialization ─────────────────────────────────────────────

    def current_preferences(self) -> Preferences:
        return replace(self._preferences)

    def _font_choices(self) -> list[str]:
        choices = [f for f in CHAT_FONT_CHOICES if f != "PingFang SC Medium"]
        if self._preferences.chat_font_family and self._preferences.chat_font_family not in choices:
            choices.append(self._preferences.chat_font_family)
        return choices

    def _load_shortcuts(self) -> list[dict[str, Any]]:
        return load_custom_shortcuts(getattr(self._window, "_settings", None))

    def _load_disabled_providers(self) -> set[str]:
        return load_disabled_provider_ids(getattr(self._window, "_settings", None))

    def _save_disabled_providers(self, disabled: set[str]) -> None:
        save_disabled_provider_ids(getattr(self._window, "_settings", None), disabled)

    def _all_configured_providers(self) -> list[Any]:
        """Return all configured providers (including disabled ones) from config or window."""
        w = self._window
        cfg_obj = getattr(w, "config", None)
        cfg_list = list(getattr(cfg_obj, "providers", None) or ())
        win_list = list(getattr(w, "providers", None) or ())
        if cfg_list:
            # If a test replaced window.providers directly with custom objects not in config, honor win_list.
            if win_list and all(item not in cfg_list for item in win_list):
                cfg_ids = {provider_group_id(c) for c in cfg_list}
                if not any(provider_group_id(c) in cfg_ids for c in win_list):
                    return win_list
            return cfg_list
        return win_list

    def _user_data_dir(self) -> Path:
        return user_config_path(getattr(self._window, "user_config_path", None)).parent

    def _load_no_proxy(self) -> str:
        settings = getattr(self._window, "_settings", None)
        if settings is not None:
            try:
                raw = settings.value("network/no_proxy", None)
                if isinstance(raw, str):
                    return raw
            except Exception:
                _LOG.debug("读取 network/no_proxy 设置失败，回退环境变量", exc_info=True)
        return str(os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "")

    def _capture_initial_no_proxy_env(self) -> None:
        if not hasattr(self._window, "_initial_no_proxy_env"):
            self._window._initial_no_proxy_env = {
                "NO_PROXY": os.environ.get("NO_PROXY"),
                "no_proxy": os.environ.get("no_proxy"),
            }

    def _save_no_proxy(self, value: str) -> None:
        clean = str(value or "").strip()[:512]
        self._capture_initial_no_proxy_env()
        settings = getattr(self._window, "_settings", None)
        if settings is not None:
            try:
                settings.setValue("network/no_proxy", clean)
                settings.sync()
            except Exception:
                _LOG.debug("持久化 network/no_proxy 设置失败", exc_info=True)
        if clean:
            os.environ["NO_PROXY"] = clean
            os.environ["no_proxy"] = clean
        else:
            os.environ.pop("NO_PROXY", None)
            os.environ.pop("no_proxy", None)

    def _reset_no_proxy_env(self) -> None:
        initial = getattr(self._window, "_initial_no_proxy_env", None)
        if isinstance(initial, dict):
            for key in ("NO_PROXY", "no_proxy"):
                orig = initial.get(key)
                if orig is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = orig
        else:
            os.environ.pop("NO_PROXY", None)
            os.environ.pop("no_proxy", None)

    def _project_provider_file(self) -> Path:
        """Return the active project-layer config file, honoring borrowed workspace overrides."""
        from codepulse import model_scope

        w = self._window
        override = getattr(getattr(w, "_model_runtime", None), "source_override", None)
        if override is not None:
            override_path = Path(override)
            user_file = user_config_path(getattr(w, "user_config_path", None))
            if not model_scope.same_path(override_path, user_file):
                return override_path
        return project_config_path(w.project)

    def _provider_file_for_origin(self, origin: str | None) -> Path:
        w = self._window
        norm = str(origin or "").strip().lower()
        if norm == "magpie":
            return magpie_overlay_path()
        if norm == "project":
            return self._project_provider_file()
        return user_config_path(getattr(w, "user_config_path", None))

    def _raw_provider_credentials(self, origin: str | None = None) -> dict[str, str]:
        """Preserve `${ENV_VAR}` placeholders (explicit or implicit preset env) from disk."""
        creds: dict[str, str] = {}
        paths = (
            [self._provider_file_for_origin(origin)]
            if origin
            else [
                user_config_path(getattr(self._window, "user_config_path", None)),
                self._project_provider_file(),
            ]
        )
        for path in paths:
            try:
                if path.is_file():
                    raw = read_mapping(path)
                    for row in raw.get("providers") or ():
                        if isinstance(row, dict):
                            name = str(row.get("name") or row.get("use") or "")
                            model = str(row.get("model") or "")
                            val = row.get("api_key")
                            resolved_ref = ""
                            if name and isinstance(val, str) and "$" in val:
                                resolved_ref = val
                            elif name and (val is None or not str(val).strip()):
                                preset = resolve_provider(str(row.get("use") or ""))
                                if preset is not None and preset.api_key_required and preset.api_key_env:
                                    resolved_ref = "${" + preset.api_key_env + "}"
                            if resolved_ref:
                                if model:
                                    creds[f"{name}\0{model}"] = resolved_ref
                                creds.setdefault(name, resolved_ref)
            except Exception:
                _LOG.debug("读取模型配置中的环境变量占位符失败：%s", path, exc_info=True)
        return creds

    @staticmethod
    def _provider_version(path: Path) -> str:
        # MCP and media settings share this YAML file and save independently.
        # Compare the raw provider section, including entries hidden by overrides.
        rows = read_mapping(path).get("providers") or []
        raw = json.dumps(rows, default=str, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _build_provider_groups(self) -> list[dict[str, Any]]:
        """Group flat ProviderConfig items into provider rows matching the HTML UI."""
        # Rebuilding rows for quota or latency changes must not silently rebase
        # an open editor onto a different on-disk catalogue.
        if not self._provider_versions:
            for origin in ("user", "project"):
                path = self._provider_file_for_origin(origin)
                try:
                    self._provider_versions[path] = self._provider_version(path)
                except (ConfigError, OSError, TypeError, ValueError):
                    # An unreadable existing file cannot safely be overwritten.
                    self._provider_versions[path] = None
        raw_creds_by_origin = {
            "user": self._raw_provider_credentials("user"),
            "project": self._raw_provider_credentials("project"),
        }
        disabled_ids = self._load_disabled_providers()
        groups_by_key: dict[str, list[Any]] = {}
        order: list[str] = []
        for cfg in self._all_configured_providers():
            group_key = provider_group_id(cfg)
            if group_key not in groups_by_key:
                groups_by_key[group_key] = []
                order.append(group_key)
            groups_by_key[group_key].append(cfg)

        internal_groups: list[dict[str, Any]] = []
        ui_rows: list[dict[str, Any]] = []
        for key in order:
            items = groups_by_key[key]
            first = items[0]
            first_name = str(getattr(first, "name", "") or key)
            display_name = str(getattr(first, "display_name", "") or first_name or key)
            origin = str(getattr(first, "origin", "") or "")
            if origin not in {"user", "project", "magpie"}:
                origin = "user"
            origin_path = self._provider_file_for_origin(origin)
            untrusted = any(bool(getattr(cfg, "untrusted", False)) for cfg in items)
            base_url = str(getattr(first, "base_url", "") or "")
            raw_creds = raw_creds_by_origin.get(origin, {})
            first_model = str(getattr(first, "model", "") or "")
            raw_key = (
                "" if untrusted
                else (
                    raw_creds.get(f"{first_name}\0{first_model}")
                    or raw_creds.get(first_name)
                    or str(getattr(first, "api_key", "") or "")
                )
            )
            masked = _mask_api_key(raw_key)
            models = [str(getattr(cfg, "model", "")) for cfg in items if getattr(cfg, "model", "")]
            provider_key = str(getattr(first, "provider", "") or "")
            protocol = str(getattr(first, "protocol", "openai-compat") or "openai-compat")
            model_details: list[dict[str, Any]] = []
            for cfg in items:
                model_id = str(getattr(cfg, "model", "") or "")
                if not model_id:
                    continue
                default_lbl = model_selector_labels(provider_key, model_id)[1]
                caps = set(getattr(cfg, "capabilities", ()) or ())
                cw = getattr(cfg, "context_window", None)
                mo = getattr(cfg, "max_output_tokens", None)
                model_details.append({
                    "id": model_id,
                    "label": str(getattr(cfg, "model_label", "") or ""),
                    "defaultLabel": default_lbl,
                    "contextWindow": "" if cw is None else str(cw),
                    "maxOutputTokens": "" if mo is None else str(mo),
                    "vision": "vision" in caps,
                    "thinking": "thinking" in caps,
                    "reasoningInferred": bool(_inferred_reasoning_options(
                        SimpleNamespace(
                            model=model_id,
                            protocol=protocol,
                            provider=provider_key,
                            reasoning_dialect="",
                            reasoning_efforts=(),
                        )
                    )),
                    "reasoningDialect": str(getattr(cfg, "reasoning_dialect", "") or ""),
                    "reasoningEfforts": list(getattr(cfg, "reasoning_efforts", ()) or ()),
                    "capabilities": sorted(caps),
                    "detailText": _model_detail_text(provider_key, model_id),
                })
            internal_groups.append({
                "id": key,
                "items": list(items),
                "raw_key": raw_key,
                "masked_key": masked,
                "origin": origin,
                "origin_path": origin_path,
                "untrusted": untrusted,
            })
            ui_rows.append({
                "id": key,
                "name": display_name,
                "providerKey": provider_key,
                "protocol": protocol,
                "origin": origin,
                "originPath": str(origin_path),
                "managed": origin == "magpie",
                "untrusted": untrusted,
                "enabled": not untrusted and key not in disabled_ids,
                "url": base_url,
                "apiKey": masked,
                "useCustomProtocol": bool(getattr(first, "use_custom_protocol", False)),
                "reasoningEfforts": list(getattr(first, "reasoning_efforts", ()) or ()),
                "capabilities": sorted(set(getattr(first, "capabilities", ()) or ())),
                "models": models or ["auto-fetched"],
                "customModels": models,
                "modelDetails": model_details,
                "status": "ok",
                "latency": self._get_provider_latency(key),
            })
        self._provider_groups = internal_groups
        return ui_rows

    def _comfyui_paths_and_sections(self) -> tuple[Path, Path, dict[str, Any], dict[str, Any]]:
        w = self._window
        config_path = w._model_config_path()
        snapshot = MappingSnapshot()
        img_path = config_path
        vid_path = config_path
        img_raw: dict[str, Any] = {}
        vid_raw: dict[str, Any] = {}
        try:
            img_path = image_config_path(
                w.project,
                user_config=getattr(w, "user_config_path", None),
                fallback=config_path,
                read_config=snapshot,
                scope=w.model_scope,
            )
            data = snapshot(img_path).get("image_generation", {})
            if isinstance(data, dict):
                img_raw = data
        except (ConfigError, OSError):
            pass
        try:
            vid_path = video_config_path(
                w.project,
                user_config=getattr(w, "user_config_path", None),
                fallback=config_path,
                read_config=snapshot,
                scope=w.model_scope,
            )
            data = snapshot(vid_path).get("video_generation", {})
            if isinstance(data, dict):
                vid_raw = data
        except (ConfigError, OSError):
            pass
        return img_path, vid_path, img_raw, vid_raw

    def _build_comfyui_state(self) -> dict[str, Any]:
        _img_path, _vid_path, img_raw, vid_raw = self._comfyui_paths_and_sections()
        comfy_img = img_raw.get("comfyui") if isinstance(img_raw.get("comfyui"), dict) else {}
        image_url = str(comfy_img.get("base_url") or "").strip()
        video_url = str(vid_raw.get("base_url") or "").strip()
        raw_url = image_url or video_url

        img_wf = comfy_img.get("workflow") if isinstance(comfy_img.get("workflow"), dict) else {}
        vid_wf = vid_raw.get("workflow") if isinstance(vid_raw.get("workflow"), dict) else {}

        image_mode = (
            "preset" if comfy_img.get("profile") == comfyui_presets.PROFILE
            else ("custom" if img_wf else "none")
        )
        image_preset = str(comfy_img.get("preset") or img_raw.get("quality") or "best").strip()
        if image_preset not in comfyui_presets.IMAGE_PRESETS:
            image_preset = "best"
        if image_mode == "preset":
            image_wf_summary = f"MOSS 内置预设 · {comfyui_presets.IMAGE_PRESETS[image_preset][0]}"
        elif image_mode == "custom":
            image_wf_summary = f"自定义工作流（{len(img_wf)} 个节点）"
        else:
            image_wf_summary = "尚未配置工作流"

        video_mode = (
            "preset" if vid_raw.get("profile") == comfyui_presets.PROFILE
            else ("custom" if vid_wf else "none")
        )
        video_preset = str(vid_raw.get("preset") or "best").strip()
        if video_preset not in comfyui_presets.VIDEO_PRESETS:
            video_preset = "best"
        if video_mode == "preset":
            video_wf_summary = f"MiniMax-H3 内置预设 · {comfyui_presets.VIDEO_PRESETS[video_preset][0]}"
        elif video_mode == "custom":
            video_wf_summary = f"自定义工作流（{len(vid_wf)} 个节点）"
        else:
            video_wf_summary = "尚未配置工作流"

        enabled_tools = set(self._preferences.enabled_tools)
        image_enabled = "generate_image" in enabled_tools and (
            img_raw.get("backend") == "comfyui" or bool(image_url) or not img_raw
        )
        video_enabled = "generate_video" in enabled_tools and (bool(vid_wf) or bool(video_url) or bool(raw_url))
        return {
            "imageEnabled": bool(image_enabled),
            "videoEnabled": bool(video_enabled),
            "url": _host_display_url(raw_url) or "未配置",
            "rawUrl": raw_url,
            "imageUrl": image_url or raw_url,
            "videoUrl": video_url or raw_url,
            "imageMode": image_mode,
            "imagePreset": image_preset,
            "imageWorkflowSummary": image_wf_summary,
            "hasImageWorkflow": bool(img_wf),
            "videoMode": video_mode,
            "videoPreset": video_preset,
            "workflow": video_wf_summary,
            "hasVideoWorkflow": bool(vid_wf),
            "imagePresets": [[k, v[0]] for k, v in comfyui_presets.IMAGE_PRESETS.items()],
            "videoPresets": [[k, v[0]] for k, v in comfyui_presets.VIDEO_PRESETS.items()],
        }

    def _build_mcp_state(self) -> list[dict[str, Any]]:
        w = self._window
        project_root = Path(w.project).resolve()
        user_cfg = getattr(w, "user_config_path", None)
        live = dict(getattr(w, "mcp_summary", ()) or ())
        trust_path = getattr(w, "mcp_trust_path", None) or mcp_trust.DEFAULT_TRUST_PATH
        try:
            rows = mcp_server_rows(project_root, user_config=user_cfg, trust_path=trust_path, live=live)
        except Exception:
            _LOG.debug("读取 MCP 列表失败", exc_info=True)
            return []
        catalog_path = resolve_catalog_path(trust_path)
        out: list[dict[str, Any]] = []
        for item in rows:
            cfg = item["config"]
            if cfg.type == "http":
                cmd_text = str(cfg.url or "")
                kv_map = dict(getattr(cfg, "headers", None) or {})
            else:
                cmd_text = subprocess.list2cmdline([cfg.command, *cfg.args])
                kv_map = dict(getattr(cfg, "env", None) or {})
            # Even an innocuous header or environment variable can contain
            # an expanded credential. Never send its value to WebEngine.
            kv_masked = "\n".join(f"{key}=••••••••" for key in kv_map)
            shown_cmd = _mcp_display_command(cfg.type, cmd_text)
            disabled_tools = set(getattr(cfg, "disabled_tools", ()) or ())
            cached_tools: list[dict[str, Any]] = []
            try:
                cached = load_cached_tools(project_root, cfg, item["fingerprint"], path=catalog_path)
                if cached:
                    cached_tools = [
                        {
                            "name": str(t.name),
                            "desc": str(getattr(t, "description", "") or ""),
                            "enabled": str(t.name) not in disabled_tools,
                        }
                        for t in cached
                    ]
            except Exception:
                _LOG.debug("读取 MCP 缓存工具目录失败：%s", item.get("name"), exc_info=True)
            enabled_tool_count = sum(1 for t in cached_tools if t["enabled"])
            entry: dict[str, Any] = {
                "origin": item["origin"],
                "name": item["name"],
                "enabled": bool(item["enabled"]),
                "trusted": bool(item["trusted"]),
                "fp": str(item["fingerprint"] or ""),
                "type": str(cfg.type),
                "cmd": shown_cmd,
                "brief": shown_cmd.split("://", 1)[-1] if cfg.type == "http" else shown_cmd,
                "kv": kv_masked,
                "kvMasked": kv_masked,
                "hasSecretKv": bool(kv_map),
                "toolCount": len(cached_tools),
                "enabledToolCount": enabled_tool_count,
                "tools": cached_tools,
            }
            live_status = live.get(item["name"], "")
            if item["enabled"] and live_status.startswith("连接失败"):
                entry["probe"] = {"ok": False, "ms": 0, "msg": "连接失败，请检查服务地址与认证设置"}
            out.append(entry)
        return out

    def _build_trust_dirs(self) -> list[str]:
        try:
            from codepulse.permission.persist import local_directories
            return [str(p) for p in local_directories(self._window.project)]
        except Exception:
            return []

    @staticmethod
    def _parse_rule_display(rule_expr: str, effect: str) -> dict[str, str]:
        raw = str(rule_expr or "").strip()
        match = re.fullmatch(r"\s*([\w*-]+)\((.*)\)\s*", raw, re.S)
        if match:
            tool = match.group(1).strip()
            pattern = match.group(2)
        else:
            tool = raw
            pattern = "*"
        return {
            "effect": "deny" if str(effect).lower() == "deny" else "allow",
            "tool": tool,
            "pattern": pattern,
            "rule": raw,
        }

    def _build_permission_rules(self) -> list[dict[str, str]]:
        try:
            from codepulse.permission.persist import list_user_rules
            entries = list_user_rules(self._user_data_dir())
            return [self._parse_rule_display(item["rule"], item["effect"]) for item in entries]
        except Exception:
            return []

    def _build_project_policy(self) -> dict[str, Any]:
        from codepulse.permission.persist import user_permissions_path

        rules_file = str(user_permissions_path(self._user_data_dir()))
        try:
            from codepulse.permission.rule import RuleSet
            ruleset = RuleSet(self._window.project, user_dir=self._user_data_dir())
            policies = list(ruleset.policies)
            scope_by_path = {path: scope for scope, path in zip(("user", "project", "local"), ruleset.paths)}
            broad_grants = [
                {
                    "scope": scope_by_path.get(rule.source, "local"),
                    "tool": rule.tool,
                    "pattern": rule.pattern,
                    "rule": rule.tool if (rule.matcher is None and rule.pattern == "*") else f"{rule.tool}({rule.pattern})",
                    "effect": rule.effect,
                }
                for rule in ruleset.broad_grants
            ]
        except Exception:
            policies = []
            broad_grants = []
        if not policies:
            return {
                "path": ".codepulse/permissions.yaml",
                "rulesFile": rules_file,
                "summary": "# 当前工作区未配置项目级权限规则",
                "hasPending": False,
                "count": 0,
                "broadGrants": broad_grants,
            }
        paths = " · ".join(str(p.path) for p in policies)
        summaries = "\n\n".join(
            f"# {p.path} ({'待确认' if getattr(p, 'pending', False) else '已信任'})\n"
            f"{p.summary or '当前配置没有扩权规则。'}"
            for p in policies
        )
        has_pending = any(getattr(p, "pending", False) for p in policies)
        return {
            "path": paths,
            "rulesFile": rules_file,
            "summary": summaries,
            "hasPending": has_pending,
            "count": len(policies),
            "broadGrants": broad_grants,
        }

    def _build_config_trust(self) -> bool:
        try:
            from codepulse import config_trust
            trust_map = config_trust.load_trust(getattr(self._window, "config_trust_path", None))
            return bool(trust_map.get(str(Path(self._window.project).resolve())))
        except Exception:
            return False

    def _memory_manager(self):
        manager = getattr(self._window, "memory_manager", None)
        if manager is not None:
            return manager
        from codepulse.memory.manager import MemoryManager
        return MemoryManager(self._window.project)

    def _build_memory_notes(self) -> list[dict[str, str]]:
        try:
            notes = list(self._memory_manager().load_all())
        except Exception:
            return []
        result: list[dict[str, str]] = []
        self._displayed_note_versions = {(item.scope, item.path.name): item.version for item in notes}
        for item in notes:
            result.append({
                "version": item.version,
                "scope": str(getattr(item, "scope", "project") or "project"),
                "name": str(getattr(item, "name", "") or item.path.stem).strip(),
                "description": str(getattr(item, "description", "") or "").strip(),
                "filename": str(item.path.name),
            })
        return result

    def _build_tools_catalog(self) -> dict[str, Any]:
        capabilities = [
            {
                "key": key,
                "title": title,
                "desc": desc,
                "tools": list(names),
            }
            for key, title, desc, names in TOOL_CAPABILITIES
        ]
        groups: list[dict[str, Any]] = []
        included: set[str] = set()
        raw_groups = list(TOOL_GROUPS)
        remaining = set(BUILTIN_TOOLS) - {name for _, names in raw_groups for name in names}
        if remaining:
            raw_groups.append(("其他工具", tuple(name for name in BUILTIN_TOOLS if name in remaining)))
        for title, names in raw_groups:
            items = []
            for name in names:
                if name in included or name not in BUILTIN_TOOLS:
                    continue
                included.add(name)
                items.append({
                    "id": name,
                    "title": TOOL_TITLES.get(name, tool_label(name)),
                    "desc": TOOL_DESCRIPTIONS.get(name, ""),
                })
            if items:
                groups.append({"title": title, "items": items})
        from codepulse.desktop.settings.optional_features import dependency_status
        return {
            "dependencies": dependency_status(),
            "capabilities": capabilities,
            "groups": groups,
            "defaults": list(Preferences.enabled_tools),
        }

    def _build_wallpaper_state(self) -> dict[str, Any]:
        w = self._window
        sel = str(getattr(self._builder, "_background_selection", "") or getattr(w, "background_image_path", "") or "")
        name = ""
        if sel:
            if sel == str(getattr(w, "background_image_path", "") or "") and getattr(w, "background_image_name", ""):
                name = str(w.background_image_name)
            else:
                name = Path(sel).name
        return {
            "path": sel,
            "name": name,
            "hasImage": bool(sel),
            "effectsEnabled": bool(self._preferences.wallpaper_effects_enabled),
        }

    def _build_visual_plugins(self) -> list[dict[str, Any]]:
        try:
            from codepulse.desktop.plugins.registry import list_visual_theme_plugins
            out: list[dict[str, Any]] = []
            for plugin in list_visual_theme_plugins():
                enabled = bool(plugin.is_enabled(self._window))
                out.append({
                    "key": str(plugin.key),
                    "title": "透明主题与动效" if plugin.key == "transparent-theme" else str(plugin.title),
                    "desc": "当前已启用动态壁纸与玻璃特效" if enabled else str(plugin.description),
                    "enabled": enabled,
                })
            return out
        except Exception:
            return []

    def build_initial_state(self) -> dict[str, Any]:
        prefs = self._preferences
        try:
            config_path = str(self._window._model_config_path())
        except Exception:
            config_path = "~/.codepulse/config.yaml"
        font_lo, font_hi = APPEARANCE_BOUNDS["chat_font_size"]
        code_lo, code_hi = APPEARANCE_BOUNDS["code_font_size"]
        glass_lo, glass_hi = APPEARANCE_BOUNDS["glass_opacity"]
        sb_lo, sb_hi = APPEARANCE_BOUNDS["scrollbar_width"]
        provider_rows = self._build_provider_groups()
        return {
            "capabilityMode": prefs.capability_mode if prefs.capability_mode in {"fast", "balanced", "thorough"} else "balanced",
            "queue": prefs.queue_send_mode if prefs.queue_send_mode in {"immediate", "queue"} else "immediate",
            "sendKey": prefs.send_shortcut if prefs.send_shortcut in {"enter", "ctrl_enter"} else "enter",
            "notify": bool(prefs.notify_on_complete),
            "nosleep": bool(prefs.prevent_sleep_during_turn),
            "replyReview": bool(prefs.reply_review_enabled),
            "autoCheckpoints": bool(prefs.auto_checkpoints_enabled),
            "theme": prefs.theme if prefs.theme in {"light", "dark", "system"} else "dark",
            "resolvedTheme": theme.resolve(prefs.theme, app=QApplication.instance()),
            "pendingTheme": self._pending_theme_target(),
            "font": prefs.chat_font_family,
            "fontChoices": self._font_choices(),
            "fontSize": max(font_lo, min(font_hi, int(prefs.chat_font_size))),
            "uiFontSize": prefs.ui_font_size,
            "codeSize": max(code_lo, min(code_hi, int(prefs.code_font_size))),
            "codeWordWrap": bool(prefs.code_word_wrap),
            "glassOpacity": max(glass_lo, min(glass_hi, int(prefs.glass_opacity))),
            "wallpaper": self._build_wallpaper_state(),
            "visualPlugins": self._build_visual_plugins(),
            "startupAnimation": bool(prefs.startup_animation),
            "streamAnimation": bool(prefs.stream_animation),
            "autoScroll": bool(prefs.auto_scroll_chat),
            "smoothScroll": bool(prefs.smooth_scroll),
            "scrollbarWidth": max(sb_lo, min(sb_hi, int(prefs.scrollbar_width))),
            "usage": bool(prefs.show_usage),
            "thinking": bool(prefs.show_thinking),
            "expand": bool(prefs.expand_activity_details),
            "customInstructions": str(prefs.custom_instructions or ""),
            "autoMemory": bool(prefs.auto_memory_enabled),
            "memoryNotes": self._build_memory_notes(),
            "shortcuts": self._load_shortcuts(),
            "providers": provider_rows,
            "quotaEnabled": bool(prefs.provider_quota_enabled),
            "providerQuotas": self._build_provider_quotas_state(
                provider_rows,
                enabled_override=bool(prefs.provider_quota_enabled),
            ),
            "providerOriginFilter": "all",
            "providerCatalog": _build_provider_catalog_payload(),
            "defaultReasoningLevel": prefs.default_reasoning_level if prefs.default_reasoning_level in REASONING_LEVELS else "",
            "autoCompact": bool(prefs.auto_compact_enabled),
            "comfyui": self._build_comfyui_state(),
            "enabledTools": list(prefs.enabled_tools),
            "toolsCatalog": self._build_tools_catalog(),
            "mcp": self._build_mcp_state(),
            "mcpStatusFilter": "all",
            "mcpOriginFilter": "all",
            "perm": prefs.permission_mode if prefs.permission_mode in {"default", "acceptEdits", "bypassPermissions"} else "default",
            "confirmFull": bool(prefs.confirm_full_access),
            "sandbox": bool(prefs.os_sandbox_enabled),
            "policyRules": self._build_permission_rules(),
            "projectPolicy": self._build_project_policy(),
            "configTrusted": self._build_config_trust(),
            "trustDirs": self._build_trust_dirs(),
            "shell": prefs.terminal_shell if prefs.terminal_shell in {"auto", "git_bash", "powershell", "cmd"} else "auto",
            "terminalScrollback": int(prefs.terminal_scrollback) if int(prefs.terminal_scrollback) in TERMINAL_SCROLLBACK_CHOICES else 2000,
            "proxy": str(prefs.proxy_url or ""),
            "noProxy": self._load_no_proxy(),
            "configPath": config_path,
            "account": self._build_account_state(),
        }

    def _host_reveal_params(self) -> dict[str, Any] | None:
        """计算主窗口右上角扩散圆在设置浮窗坐标系下的圆心、结束半径与时长。"""
        if self._web_view is None or not isValid(self._web_view) or not isValid(self._window):
            return None
        from codepulse.desktop.theme.desktop_theme_transition import ThemeReveal

        try:
            rect = self._window.rect()
            reveal = getattr(self._window, "_theme_reveal", None)
            has_active_reveal = (
                reveal is not None and isValid(reveal) and not getattr(reveal, "_finished", False)
            )
            if has_active_reveal:
                host_pt = reveal.origin.toPoint()
                host_radius = float(reveal.max_radius)
            else:
                host_pt = rect.topRight()
                host_radius = max(
                    math.hypot(corner.x() - host_pt.x(), corner.y() - host_pt.y())
                    for corner in (rect.topLeft(), rect.topRight(), rect.bottomLeft(), rect.bottomRight())
                ) + 2.0
            host_global = self._window.mapToGlobal(host_pt)
            local_pt = self._web_view.mapFromGlobal(host_global)
            zoom = float(self._web_view.zoomFactor() or 1.0)
            if zoom <= 0:
                zoom = 1.0
            ox = float(local_pt.x()) / zoom
            oy = float(local_pt.y()) / zoom
            vw = float(self._web_view.width()) / zoom
            vh = float(self._web_view.height()) / zoom
            local_max = math.hypot(max(abs(ox), abs(vw - ox)), max(abs(oy), abs(vh - oy))) + 4.0
            # 主窗 ThemeReveal.max_radius 已包含可见设置浮窗四角，活跃态严格复用 host_radius / zoom，
            # 确保双窗在相同时长内以完全一致的半径速率同步扩张。
            end_radius = (host_radius / zoom) if has_active_reveal else max(host_radius / zoom, local_max)
            return {
                "x": round(ox, 2),
                "y": round(oy, 2),
                "endRadius": round(end_radius, 2),
                "duration": int(ThemeReveal.DURATION_MS),
            }
        except RuntimeError:
            return None

    def _pending_theme_target(self) -> str | None:
        from codepulse.desktop.theme.desktop_theme_transition import pending_theme_switch

        return pending_theme_switch(self._window)

    def _can_sync_reveal(self) -> bool:
        if not self._alive or not self._js_ready:
            return False
        if self._dialog is None or self._web_view is None or not isValid(self._dialog) or not isValid(self._web_view):
            return False
        if not self._dialog.isVisible() or not self._web_view.isVisible():
            return False
        reveal = getattr(self._window, "_theme_reveal", None)
        return reveal is not None and isValid(reveal) and not getattr(reveal, "_finished", False)

    def push_external_appearance(self, preferences: Preferences) -> None:
        """Sync theme/font changes made outside the settings dialog into HTML."""
        if not self._alive:
            return
        self._preferences = replace(
            self._preferences,
            theme=preferences.theme,
            chat_font_family=preferences.chat_font_family,
            chat_font_size=preferences.chat_font_size,
            ui_font_size=preferences.ui_font_size,
            code_font_size=preferences.code_font_size,
            glass_opacity=preferences.glass_opacity,
            scrollbar_width=preferences.scrollbar_width,
            wallpaper_effects_enabled=preferences.wallpaper_effects_enabled,
        )
        self._sync_webview_background(preferences.theme)
        font_lo, font_hi = APPEARANCE_BOUNDS["chat_font_size"]
        code_lo, code_hi = APPEARANCE_BOUNDS["code_font_size"]
        glass_lo, glass_hi = APPEARANCE_BOUNDS["glass_opacity"]
        sb_lo, sb_hi = APPEARANCE_BOUNDS["scrollbar_width"]
        patch: dict[str, Any] = {
            "theme": preferences.theme,
            "resolvedTheme": theme.resolve(preferences.theme, app=QApplication.instance()),
            "pendingTheme": self._pending_theme_target(),
            "font": preferences.chat_font_family,
            "fontChoices": self._font_choices(),
            "fontSize": max(font_lo, min(font_hi, int(preferences.chat_font_size))),
            "uiFontSize": preferences.ui_font_size,
            "codeSize": max(code_lo, min(code_hi, int(preferences.code_font_size))),
            "glassOpacity": max(glass_lo, min(glass_hi, int(preferences.glass_opacity))),
            "scrollbarWidth": max(sb_lo, min(sb_hi, int(preferences.scrollbar_width))),
            "wallpaper": self._build_wallpaper_state(),
        }
        reveal_params = self._host_reveal_params()
        if reveal_params is not None:
            patch["themeOrigin"] = reveal_params
        if self._can_sync_reveal():
            patch["themeRevealSync"] = True
        self._emit_or_queue_external_patch(patch)

    def push_external_providers(self) -> None:
        """Sync provider/config updates from disk into an open settings window."""
        if not self._alive:
            return
        provider_rows = self._build_provider_groups()
        patch = {
            "providers": provider_rows,
            "quotaEnabled": self._quota_enabled(),
            "providerQuotas": self._build_provider_quotas_state(provider_rows),
            "comfyui": self._build_comfyui_state(),
            "mcp": self._build_mcp_state(),
        }
        self._emit_or_queue_external_patch(patch)

    def push_external_quota_state(self) -> None:
        """Push provider-quota plugin enablement and overview into an open settings window."""
        if not self._alive:
            return
        provider_rows = self._build_provider_groups()
        self._emit_or_queue_external_patch({
            "quotaEnabled": self._quota_enabled(),
            "providerQuotas": self._build_provider_quotas_state(provider_rows),
        })

    def on_provider_quota_toggled(self, enabled: bool) -> None:
        """Sync bridge snapshot, close login dialogs when disabled, and hot-update HTML."""
        flag = bool(enabled)
        self._preferences = replace(self._preferences, provider_quota_enabled=flag)
        if not flag:
            open_dialogs = getattr(self, "_open_quota_dialogs", None)
            if isinstance(open_dialogs, dict):
                for dlg in list(open_dialogs.values()):
                    if dlg is not None and isValid(dlg):
                        try:
                            dlg._finalize_close()
                            dlg.close()
                        except Exception:
                            pass
                open_dialogs.clear()
        self.push_external_quota_state()

    def _sync_webview_background(self, theme_name: str) -> None:
        if self._web_view is None or not isValid(self._web_view):
            return
        try:
            self._web_view.page().setBackgroundColor(Qt.GlobalColor.transparent)
        except RuntimeError:
            pass

    def _commit_preferences(
        self,
        updated: Preferences,
        *,
        theme_changed: bool = False,
        theme_origin: QPoint | None = None,
    ) -> bool:
        previous = self._preferences
        self._preferences = updated
        if theme_changed:
            self._window._ui_theme_switch_pending = True
            self._window._ui_theme_switch_origin = theme_origin
            self._sync_webview_background(updated.theme)
        commit = getattr(self._dialog, "commit_preferences", None)
        if callable(commit):
            ok = bool(commit())
            if ok:
                # 编辑后页面已偏离打开时的快照，即使外部又把偏好改回原值也要重新同步。
                self._last_state_json = None
                self._window._appearance_controller.finish(self._window)
                self._preferences = replace(self._window.preferences)
                return True
            self._preferences = previous
            self._window._ui_theme_switch_pending = False
            self._window._ui_theme_switch_origin = None
            if theme_changed:
                self._sync_webview_background(previous.theme)
            return False
        return True

    def _reload_live_permission(self) -> None:
        w = self._window
        live_perm = getattr(w, "live_permission", None)
        if live_perm is not None and hasattr(live_perm, "reload_rules"):
            try:
                live_perm.reload_rules()
            except Exception:
                _LOG.debug("热重载主权限引擎规则失败", exc_info=True)
        runs = getattr(w, "session_runs", None)
        run = runs.current() if runs is not None and hasattr(runs, "current") else None
        if run is not None and getattr(run, "running", False):
            runner = getattr(run, "runner", None)
            run_perm = getattr(runner, "live_permission", None) if runner is not None else None
            if run_perm is not None and run_perm is not live_perm and hasattr(run_perm, "reload_rules"):
                loop = getattr(runner, "loop", None)
                if loop is not None and loop.is_running() and not loop.is_closed():
                    try:
                        loop.call_soon_threadsafe(run_perm.reload_rules)
                    except RuntimeError:
                        if not loop.is_closed():
                            raise
                else:
                    try:
                        run_perm.reload_rules()
                    except Exception:
                        _LOG.debug("热重载运行中会话权限规则失败", exc_info=True)

    # ── JS-Callable Slots ───────────────────────────────────────────────

    def _apply_preferences_payload(self, payload_json: str) -> tuple[bool, str]:
        self._last_pref_apply_meta = {}
        try:
            data = json.loads(payload_json)
            if not isinstance(data, dict):
                return False, "偏好设置格式无效"
        except ValueError:
            return False, "偏好设置格式无效"
        return self._apply_preferences_dict(data)

    def _apply_preferences_dict(self, data: dict[str, Any]) -> tuple[bool, str]:
        cur = self._preferences
        font_lo, font_hi = APPEARANCE_BOUNDS["chat_font_size"]
        code_lo, code_hi = APPEARANCE_BOUNDS["code_font_size"]
        glass_lo, glass_hi = APPEARANCE_BOUNDS["glass_opacity"]
        sb_lo, sb_hi = APPEARANCE_BOUNDS["scrollbar_width"]

        new_theme = str(data.get("theme", cur.theme))
        if new_theme not in {"light", "dark", "system"}:
            new_theme = cur.theme
        new_cap = str(data.get("capabilityMode", cur.capability_mode))
        if new_cap not in {"fast", "balanced", "thorough"}:
            new_cap = cur.capability_mode
        new_queue = str(data.get("queue", cur.queue_send_mode))
        if new_queue not in {"immediate", "queue"}:
            new_queue = cur.queue_send_mode
        new_send = str(data.get("sendKey", cur.send_shortcut))
        if new_send not in {"enter", "ctrl_enter"}:
            new_send = cur.send_shortcut
        new_perm = str(data.get("perm", cur.permission_mode))
        if new_perm not in {"default", "acceptEdits", "bypassPermissions"}:
            new_perm = cur.permission_mode
        enable_full = new_perm == "bypassPermissions" and cur.permission_mode != new_perm
        disable_sandbox = cur.os_sandbox_enabled and not bool(data.get("sandbox", True))
        if enable_full or disable_sandbox:
            from codepulse.desktop.chat.desktop_full_access import confirm_access_change
            if not confirm_access_change(self._dialog, full_access=enable_full, disable_sandbox=disable_sandbox):
                return False, "已取消权限变更"
        new_shell = str(data.get("shell", cur.terminal_shell))
        if new_shell not in {"auto", "git_bash", "powershell", "cmd"}:
            new_shell = cur.terminal_shell
        new_font = str(data.get("font", cur.chat_font_family))
        if new_font not in CHAT_FONT_CHOICES:
            new_font = cur.chat_font_family
        try:
            font_size = max(font_lo, min(font_hi, int(data.get("fontSize", cur.chat_font_size))))
        except (TypeError, ValueError):
            font_size = cur.chat_font_size
        try:
            ui_size = appearance_value("ui_font_size", int(data.get("uiFontSize", cur.ui_font_size)))
        except (TypeError, ValueError, OverflowError):
            ui_size = cur.ui_font_size
        try:
            code_size = max(code_lo, min(code_hi, int(data.get("codeSize", cur.code_font_size))))
        except (TypeError, ValueError):
            code_size = cur.code_font_size
        try:
            glass_opacity = max(glass_lo, min(glass_hi, int(data.get("glassOpacity", cur.glass_opacity))))
        except (TypeError, ValueError):
            glass_opacity = cur.glass_opacity
        try:
            scrollbar_width = max(sb_lo, min(sb_hi, int(data.get("scrollbarWidth", cur.scrollbar_width))))
        except (TypeError, ValueError):
            scrollbar_width = cur.scrollbar_width
        try:
            scrollback = int(data.get("terminalScrollback", cur.terminal_scrollback))
            if scrollback not in TERMINAL_SCROLLBACK_CHOICES:
                scrollback = cur.terminal_scrollback
        except (TypeError, ValueError):
            scrollback = cur.terminal_scrollback
        new_reasoning = str(data.get("defaultReasoningLevel", cur.default_reasoning_level) or "")
        if new_reasoning not in {"", *REASONING_LEVELS}:
            new_reasoning = cur.default_reasoning_level

        enabled_tools = cur.enabled_tools
        if "enabledTools" in data and isinstance(data.get("enabledTools"), list):
            valid_tools = set(BUILTIN_TOOLS)
            filtered = tuple(
                dict.fromkeys(str(t) for t in data["enabledTools"] if str(t) in valid_tools)
            )
            if not filtered:
                return False, "至少保留一项启用的内置工具"
            enabled_tools = filtered

        custom_instructions = cur.custom_instructions
        if "customInstructions" in data:
            custom_instructions = str(data.get("customInstructions") or "").strip()[:4000]

        wallpaper_effects = cur.wallpaper_effects_enabled
        if isinstance(data.get("wallpaper"), dict) and "effectsEnabled" in data["wallpaper"]:
            wallpaper_effects = bool(data["wallpaper"]["effectsEnabled"])
        elif "wallpaperEffects" in data:
            wallpaper_effects = bool(data["wallpaperEffects"])

        from codepulse.desktop.theme.desktop_theme_transition import (
            clear_pending_theme_switch,
            is_theme_transition_active,
            pending_theme_switch,
            queue_theme_switch,
        )

        proxy = str(data.get("proxy", cur.proxy_url) or "").strip()[:512]
        theme_intent = bool(data.get("themeIntent", False))
        theme_changed = new_theme != cur.theme
        theme_deferred = False
        cancelled_pending = False
        effective_theme = new_theme

        if is_theme_transition_active(self._window):
            if theme_changed:
                queued = queue_theme_switch(self._window, new_theme)
                effective_theme = cur.theme
                theme_changed = False
                theme_deferred = queued is not None
            elif theme_intent and pending_theme_switch(self._window) is not None:
                clear_pending_theme_switch(self._window)
                cancelled_pending = True
        elif theme_changed:
            clear_pending_theme_switch(self._window)

        updated = replace(
            cur,
            capability_mode=new_cap,
            queue_send_mode=new_queue,
            send_shortcut=new_send,
            notify_on_complete=bool(data.get("notify", cur.notify_on_complete)),
            prevent_sleep_during_turn=bool(data.get("nosleep", cur.prevent_sleep_during_turn)),
            reply_review_enabled=bool(data.get("replyReview", cur.reply_review_enabled)),
            auto_checkpoints_enabled=bool(data.get("autoCheckpoints", cur.auto_checkpoints_enabled)),
            theme=effective_theme,
            chat_font_family=new_font,
            chat_font_size=font_size,
            ui_font_size=ui_size,
            code_font_size=code_size,
            code_word_wrap=bool(data.get("codeWordWrap", cur.code_word_wrap)),
            glass_opacity=glass_opacity,
            wallpaper_effects_enabled=wallpaper_effects,
            startup_animation=bool(data.get("startupAnimation", cur.startup_animation)),
            stream_animation=bool(data.get("streamAnimation", cur.stream_animation)),
            auto_scroll_chat=bool(data.get("autoScroll", cur.auto_scroll_chat)),
            smooth_scroll=bool(data.get("smoothScroll", cur.smooth_scroll)),
            scrollbar_width=scrollbar_width,
            show_usage=bool(data.get("usage", cur.show_usage)),
            show_thinking=bool(data.get("thinking", cur.show_thinking)),
            expand_activity_details=bool(data.get("expand", cur.expand_activity_details)),
            custom_instructions=custom_instructions,
            auto_memory_enabled=bool(data.get("autoMemory", cur.auto_memory_enabled)),
            default_reasoning_level=new_reasoning,
            auto_compact_enabled=bool(data.get("autoCompact", cur.auto_compact_enabled)),
            enabled_tools=enabled_tools,
            permission_mode=new_perm,
            confirm_full_access=bool(data.get("confirmFull", cur.confirm_full_access)),
            os_sandbox_enabled=bool(data.get("sandbox", cur.os_sandbox_enabled)),
            terminal_shell=new_shell,
            terminal_scrollback=scrollback,
            proxy_url=proxy,
        )
        other_changed = updated != cur
        no_proxy_present = "noProxy" in data
        if (theme_deferred or cancelled_pending) and not other_changed:
            if no_proxy_present:
                new_no_proxy = str(data.get("noProxy") or "")
                if new_no_proxy != self._load_no_proxy():
                    self._save_no_proxy(new_no_proxy)
            self._last_pref_apply_meta = {
                "deferred": theme_deferred,
                "cancelledPending": cancelled_pending,
                "pendingTheme": pending_theme_switch(self._window),
            }
            return True, ""

        # 主题切换始终从主窗口右上角扩散（与顶栏切换按钮同一条视觉路线）。
        ok = self._commit_preferences(updated, theme_changed=theme_changed, theme_origin=None)
        if ok and no_proxy_present:
            self._save_no_proxy(str(data.get("noProxy") or ""))
        self._last_pref_apply_meta = {
            "deferred": theme_deferred,
            "cancelledPending": cancelled_pending,
            "pendingTheme": pending_theme_switch(self._window),
        }
        return (True, "") if ok else (False, "保存偏好设置失败")

    @Slot(str)
    def savePreferences(self, payload_json: str) -> None:
        self._apply_preferences_payload(payload_json)

    @Slot(str, result=str)
    def savePreferencesWithAck(self, payload_json: str) -> str:
        ok, err = self._apply_preferences_payload(payload_json)
        meta = dict(getattr(self, "_last_pref_apply_meta", None) or {})
        return json.dumps({
            "ok": ok,
            "error": err,
            "deferred": bool(meta.get("deferred", False)),
            "cancelledPending": bool(meta.get("cancelledPending", False)),
            "pendingTheme": meta.get("pendingTheme", self._pending_theme_target()),
        }, ensure_ascii=False)

    @Slot(str)
    def saveShortcuts(self, shortcuts_json: str) -> None:
        settings = getattr(self._window, "_settings", None)
        if settings is None:
            return
        try:
            parsed = json.loads(shortcuts_json)
            if not isinstance(parsed, list):
                return
            save_custom_shortcuts(settings, parsed)
            apply_window_shortcuts(self._window)
        except Exception as exc:
            self.stateError.emit(f"保存快捷键失败：{exc}")

    # ── Wallpaper, Visual Plugins, Memory & Tools ───────────────────────

    @Slot(result=str)
    def pickWallpaper(self) -> str:
        chosen, _ = QFileDialog.getOpenFileName(
            self._dialog, "选择壁纸", "", "图片 (*.png *.jpg *.jpeg *.webp *.bmp)"
        )
        if not chosen:
            return json.dumps({"ok": False, "error": ""}, ensure_ascii=False)
        prev = self._builder._background_selection
        self._builder._background_selection = chosen
        if not self._commit_preferences(self._preferences, theme_changed=False):
            self._builder._background_selection = prev
            return json.dumps({"ok": False, "error": "应用壁纸失败"}, ensure_ascii=False)
        return json.dumps({"ok": True, "wallpaper": self._build_wallpaper_state()}, ensure_ascii=False)

    @Slot(result=str)
    def adjustWallpaper(self) -> str:
        w = self._window
        picture = getattr(w, "_background_pixmap", None)
        if picture is None or picture.isNull():
            return json.dumps({"ok": False, "error": "请先选择一张壁纸图片"}, ensure_ascii=False)
        from codepulse.desktop.shell.desktop_panels import WallpaperEditor

        editor = WallpaperEditor(
            self._dialog,
            w,
            picture,
            self._builder._background_zoom,
            self._builder._background_focus_x,
            self._builder._background_focus_y,
        )
        if editor.exec() != QDialog.DialogCode.Accepted:
            return json.dumps({"ok": False, "error": ""}, ensure_ascii=False)
        zoom, focus_x, focus_y = editor.result_transform()
        prev_layout = (
            self._builder._background_fit,
            self._builder._background_position,
            self._builder._background_zoom,
            self._builder._background_focus_x,
            self._builder._background_focus_y,
        )
        self._builder._background_fit = "custom"
        self._builder._background_position = "center"
        self._builder._background_zoom = zoom
        self._builder._background_focus_x = focus_x
        self._builder._background_focus_y = focus_y
        if not self._commit_preferences(self._preferences, theme_changed=False):
            (
                self._builder._background_fit,
                self._builder._background_position,
                self._builder._background_zoom,
                self._builder._background_focus_x,
                self._builder._background_focus_y,
            ) = prev_layout
            return json.dumps({"ok": False, "error": "保存壁纸位置失败"}, ensure_ascii=False)
        return json.dumps({"ok": True, "wallpaper": self._build_wallpaper_state()}, ensure_ascii=False)

    @Slot(result=str)
    def clearWallpaper(self) -> str:
        prev = self._builder._background_selection
        self._builder._background_selection = ""
        if not self._commit_preferences(self._preferences, theme_changed=False):
            self._builder._background_selection = prev
            return json.dumps({"ok": False, "error": "移除壁纸失败"}, ensure_ascii=False)
        return json.dumps({"ok": True, "wallpaper": self._build_wallpaper_state()}, ensure_ascii=False)

    @Slot(str)
    def openVisualPlugin(self, plugin_key: str) -> None:
        key = str(plugin_key or "").strip()
        if not key:
            return
        from codepulse.desktop.settings.desktop_plugins import open_plugin_configuration

        QTimer.singleShot(0, self._window, lambda k=key: open_plugin_configuration(self._window, k))

    @Slot(str, str, str, result=str)
    def deleteMemoryNote(self, scope: str, filename: str, version: str | None = None) -> str:
        clean_scope = "user" if str(scope) == "user" else "project"
        clean_name = str(filename or "").strip()
        if not clean_name:
            return json.dumps({"ok": False, "error": "无效的记忆文件名"}, ensure_ascii=False)
        try:
            key = (clean_scope, clean_name)
            if version is None:
                version = getattr(self, "_displayed_note_versions", {}).get(key)
            removed = self._memory_manager().apply([{
                "action": "delete",
                "level": clean_scope,
                "filename": clean_name,
            }], versions={key: version})
            if clean_name not in removed:
                return json.dumps({"ok": False, "error": "记忆已变化或文件被占用，请核对后重试",
                                   "memoryNotes": self._build_memory_notes()}, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"ok": False, "error": f"删除记忆失败：{exc}"}, ensure_ascii=False)
        return json.dumps({"ok": True, "memoryNotes": self._build_memory_notes()}, ensure_ascii=False)

    @Slot(result=str)
    def clearProjectMemory(self) -> str:
        try:
            ok, detail = self._memory_manager().clear_result("project")
            if not ok:
                return json.dumps({"ok": False, "error": detail, "memoryNotes": self._build_memory_notes()},
                                  ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"ok": False, "error": f"清空项目记忆失败：{exc}"}, ensure_ascii=False)
        return json.dumps({"ok": True, "memoryNotes": self._build_memory_notes()}, ensure_ascii=False)

    @Slot(result=str)
    def resetToolsDefaults(self) -> str:
        defaults = Preferences.enabled_tools
        updated = replace(self._preferences, enabled_tools=tuple(defaults))
        if not self._commit_preferences(updated, theme_changed=False):
            return json.dumps({"ok": False, "error": "恢复默认工具配置失败"}, ensure_ascii=False)
        return json.dumps({
            "ok": True,
            "enabledTools": list(self._preferences.enabled_tools),
            "comfyui": self._build_comfyui_state(),
        }, ensure_ascii=False)


    # ── Native Window Chrome (Close) ────────────────────────────────────

    @Slot()
    def closeWindow(self) -> None:
        if isValid(self._dialog):
            QTimer.singleShot(0, self._dialog, self._dialog.reject)


def build_web_settings(builder):
    """Build the floating settings window hosting the reused HTML preferences UI."""
    from PySide6.QtWebChannel import QWebChannel
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
    from PySide6.QtWebEngineWidgets import QWebEngineView

    from codepulse.desktop.shell.desktop_panels import SettingsPage

    w = builder.app_window
    root = SettingsPage(w.main_panel)
    root.setWindowTitle("CodePulse · 偏好设置")

    # HTML 内部已自带圆角面板、搜索栏与关闭按钮；彻底移除 Qt 原生标题栏（含原生 ×）、
    # 关闭 DWM 重边并采用全透明 WebEngine 表面，避免四角双层边框、原生叉号闪现和 GDI 锯齿。
    root.window_layout.removeWidget(root.title_bar)
    root.title_bar.hide()
    root.window_layout.setContentsMargins(0, 0, 0, 0)
    root.corner_radius = 14
    root.native_border = False
    root.setProperty("_codepulseSettingsRoot", False)
    root.setProperty("_codepulseWebSurface", True)
    root.setStyleSheet("QDialog#settingsPage { background: transparent; border: none; }")

    allowed_base_url = QUrl.fromLocalFile(str(ASSETS_FONTS_DIR.resolve()) + "/")

    class _SettingsWebPage(QWebEnginePage):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._initial_loaded = False
            self.loadFinished.connect(self._mark_loaded)

        def _mark_loaded(self, ok: bool) -> None:
            if ok:
                self._initial_loaded = True

        def acceptNavigationRequest(self, url, nav_type, is_main_frame):
            if not is_main_frame:
                return False
            scheme = url.scheme().lower()
            if scheme in {"about", "qrc"}:
                return True
            if not self._initial_loaded and (scheme == "data" or url == allowed_base_url):
                return True
            return False

        def javaScriptConsoleMessage(self, level, message, line_number, source_id):
            _LOG.debug("SettingsWebJS[%s:%s] %s", source_id, line_number, message)

    profile = _settings_profile()
    view = QWebEngineView(root)
    view.setObjectName("settingsWebView")
    view.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    view.setStyleSheet("background: transparent; border: none;")
    view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
    page = _SettingsWebPage(profile, view)
    view.setPage(page)

    # Configure WebEngine page settings for our trusted bundled settings UI
    web_settings = page.settings()
    attr_enum = getattr(QWebEngineSettings, "WebAttribute", QWebEngineSettings)
    for attr_name, value in (
        ("JavascriptEnabled", True),
        ("LocalContentCanAccessFileUrls", True),
        ("LocalContentCanAccessRemoteUrls", False),
        ("JavascriptCanOpenWindows", False),
        ("ScrollAnimatorEnabled", True),
        ("FocusOnNavigationEnabled", True),
    ):
        attr = getattr(attr_enum, attr_name, None)
        if attr is not None:
            web_settings.setAttribute(attr, value)

    resolved_theme = theme.resolve(w.preferences.theme, app=QApplication.instance())
    page.setBackgroundColor(Qt.GlobalColor.transparent)

    bridge = SettingsWebBridge(builder, root, view, parent=root)
    channel = QWebChannel(page)
    channel.registerObject("settingsBridge", bridge)
    page.setWebChannel(channel)

    initial_state = bridge.build_initial_state()
    html = render_settings_html(initial_state, resolved_theme)
    bridge.mark_initial_sync(initial_state)
    base_url = QUrl.fromLocalFile(str(ASSETS_FONTS_DIR.resolve()) + "/")
    view.setHtml(html, base_url)
    root.window_layout.addWidget(view, 1)

    # Attach hooks expected by SettingsDialog & SilverDesktopApp
    root.web_view = view
    root.web_bridge = bridge
    root.web_channel = channel
    root.flush_pending_edits = lambda: True
    root.show_save_error = lambda msg, _ok=None: bridge.stateError.emit(str(msg or "保存设置失败"))
    root._preferences_ready = True

    def _show_category(index_or_name):
        if isinstance(index_or_name, int):
            if 0 <= index_or_name < len(WEB_CATEGORY_IDS):
                bridge.request_category(WEB_CATEGORY_IDS[index_or_name])
                return True
            return False
        bridge.request_category(str(index_or_name))
        return True

    builder._collect = bridge.current_preferences
    builder._web_bridge = bridge
    builder.show_category = _show_category
    builder.show_named_category = _show_category

    cleaned = [False]

    def _cleanup(*_):
        if cleaned[0]:
            return
        cleaned[0] = True
        app_ref = QApplication.instance()
        if app_ref is not None:
            try:
                app_ref.aboutToQuit.disconnect(_cleanup)
            except (RuntimeError, TypeError):
                pass
        bridge.shutdown()
        if isValid(page):
            try:
                page.setWebChannel(None)
            except RuntimeError:
                pass
        if isValid(view):
            try:
                view.stop()
            except RuntimeError:
                pass
            try:
                from shiboken6 import delete as _qt_delete

                _qt_delete(view)
            except RuntimeError:
                try:
                    view.deleteLater()
                except RuntimeError:
                    pass
        elif isValid(page):
            try:
                from shiboken6 import delete as _qt_delete

                _qt_delete(page)
            except RuntimeError:
                page.deleteLater()

    app = QApplication.instance()
    if app is not None:
        app.aboutToQuit.connect(_cleanup)

    # 窗口关闭后不立刻拆页面：宿主把窗口藏起来缓存复用（见 desktop_glass_account），
    # 真正销毁时再调 `_web_dispose()`，避免每次点「设置」都重建 Chromium 页面与重载 250KB HTML。
    root._web_dispose = _cleanup
    root._web_reusable = True
    QTimer.singleShot(0, view, view.setFocus)
    return root
