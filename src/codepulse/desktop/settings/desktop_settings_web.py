"""WebEngine-hosted CodePulse preferences window backed by ``settings_panel.html``."""
from __future__ import annotations

import asyncio
import base64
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
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any
from urllib.error import URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request

from codepulse.http_redirects import open_authenticated, same_http_origin
from codepulse.safe_paths import is_link

urlopen = open_authenticated

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QCursor, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from codepulse.child_env import filtered_environment, is_credential
from codepulse.config import (
    ConfigError,
    ProviderConfig,
    _expand_api_key,
    _expand_env_refs,
    _read_mcp_layer,
    _valid_provider_base_url,
    config_version,
    magpie_overlay_path,
    project_config_path,
    provider_write_guard,
    remove_mcp_server,
    save_providers,
    set_mcp_disabled_tools,
    set_mcp_server_enabled,
    set_mcp_tool_enabled,
    upsert_mcp_server,
    user_config_path,
)
from codepulse.desktop.chat.desktop_model_selection import (
    load_disabled_provider_ids,
    provider_group_id,
    save_disabled_provider_ids,
)
from codepulse.desktop.desktop_tools import BUILTIN_TOOLS, tool_label
from codepulse.desktop.settings.desktop_mcp import (
    mcp_config_layer,
    mcp_definition_from_form,
    mcp_server_rows,
    probe_mcp_server,
    refresh_window_mcp,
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
from codepulse.llm.catalog import list_provider_models
from codepulse.llm.probe import probe_provider
from codepulse.mcp.catalog_cache import load_cached_tools, resolve_catalog_path
from codepulse.mcp import trust as mcp_trust
from codepulse.mcp.trust import remember_trust
from codepulse.media import comfyui_image as comfy_img_mod
from codepulse.media import comfyui_presets
from codepulse.media.comfyui_video import save_video_config, video_config_path
from codepulse.media.image_generation import (
    ImageGenerationConfig,
    MappingSnapshot,
    image_config_path,
    read_mapping,
    save_image_config,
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
    is_loopback_url,
    model_display_name,
    model_selector_labels,
    normalize_base_url,
    resolve_capabilities,
    resolve_model,
    resolve_provider,
    suggested_models,
)
from codepulse.reasoning import (
    REASONING_LEVELS,
    REASONING_TITLES,
    _inferred_reasoning_options,
    can_disable_thinking,
)

_LOG = logging.getLogger(__name__)

SETTINGS_HTML_PATH = Path(__file__).resolve().with_name("settings_panel.html")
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
        _HTML_CACHE = SETTINGS_HTML_PATH.read_text(encoding="utf-8")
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
    if (ASSETS_FONTS_DIR / "ResourceHanRoundedCN-Medium.ttf").is_file():
        rules.append(
            "@font-face { font-family: 'Rounded Optical'; "
            "src: url('ResourceHanRoundedCN-Medium.ttf') format('truetype'), local('Resource Han Rounded CN'); "
            "font-weight: 100 500; ascent-override: 92%; descent-override: 18%; line-gap-override: 0%; }"
        )
    if (ASSETS_FONTS_DIR / "ResourceHanRoundedCN-Bold.ttf").is_file():
        rules.append(
            "@font-face { font-family: 'Rounded Optical'; "
            "src: url('ResourceHanRoundedCN-Bold.ttf') format('truetype'), "
            "local('Resource Han Rounded CN Bold'), local('Resource Han Rounded CN'); "
            "font-weight: 600 900; ascent-override: 92%; descent-override: 18%; line-gap-override: 0%; }"
        )
    if (ASSETS_FONTS_DIR / "Inter-Variable.ttf").is_file():
        rules.append(
            "@font-face { font-family: 'Inter'; "
            "src: url('Inter-Variable.ttf') format('truetype'), local('Inter'); "
            "font-weight: 100 900; }"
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
        sanitized["proxy"] = _mask_secret_url(sanitized["proxy"])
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


class SettingsWebBridge(QObject):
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
        self._alive = True
        self._js_ready = False
        self._pending_category: str | None = None
        self._pending_reopen: str | None = None
        self._pending_external_patch: dict[str, Any] = {}
        self._last_state_json: str | None = None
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
        self._lifecycle_seq = getattr(self, "_lifecycle_seq", 0) + 1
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
                if getattr(self, "_lifecycle_seq", 0) == seq else None,
            )
        else:
            self.freeze_if_hidden()

    def prepare_reopen(self) -> None:
        """Reset per-open transient state on a cached page before showing it again."""
        self._lifecycle_seq = getattr(self, "_lifecycle_seq", 0) + 1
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

    def sync_full_state(self, category: str | None = None) -> bool:
        """Push the latest state into an already-loaded page for a reopened window.

        返回 True 表示页面还要异步应用状态（宿主应等 `reopenSettled` 再上屏）。
        状态与上次完全一致时返回 False：关闭时隐藏页已重置成干净的默认视图，
        此时什么都不用做，直接 show 也不会闪旧内容。
        """
        self._preferences = replace(self._window.preferences)
        state = self.build_initial_state()
        payload = {"state": state, "category": str(category or "general")}
        raw = json.dumps(payload, ensure_ascii=False)
        if self._alive and self._js_ready and raw == self._last_state_json:
            return False
        self._last_state_json = raw
        self._pending_external_patch.clear()
        if self._alive and self._js_ready:
            self.reopenSync.emit(raw)
            return True
        self._pending_reopen = raw
        return True

    def mark_initial_sync(self, state, category: str = "general") -> None:
        """记录建页时渲染进 HTML 的初始状态，供重开时比对跳过重复同步。"""
        try:
            self._last_state_json = json.dumps(
                {"state": state, "category": str(category or "general")},
                ensure_ascii=False)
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
        self.pageReady.emit()
        pending_reopen = self._pending_reopen
        self._pending_reopen = None
        if pending_reopen:
            self.reopenSync.emit(pending_reopen)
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

    @Slot()
    def notifyReopenSettled(self) -> None:
        """JS 应用完 reopenSync 后回执，宿主才把复用的窗口上屏。"""
        if self._alive:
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
                pass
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
                pass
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
        """Preserve `${ENV_VAR}` placeholders from the provider's own config file."""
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
                            val = row.get("api_key")
                            if name and isinstance(val, str) and "$" in val:
                                creds[name] = val
            except Exception:
                pass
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
            raw_key = "" if untrusted else raw_creds.get(first_name) or str(getattr(first, "api_key", "") or "")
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
                pass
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
        for item in notes:
            result.append({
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
            "perm": "bypassPermissions" if prefs.permission_mode == "bypassPermissions" else "default",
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
                pass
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
                        pass

    # ── JS-Callable Slots ───────────────────────────────────────────────

    def _apply_preferences_payload(self, payload_json: str) -> tuple[bool, str]:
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
        if new_perm not in {"default", "bypassPermissions"}:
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

        proxy = str(data.get("proxy", cur.proxy_url) or "").strip()[:512]
        theme_changed = new_theme != cur.theme

        updated = replace(
            cur,
            capability_mode=new_cap,
            queue_send_mode=new_queue,
            send_shortcut=new_send,
            notify_on_complete=bool(data.get("notify", cur.notify_on_complete)),
            prevent_sleep_during_turn=bool(data.get("nosleep", cur.prevent_sleep_during_turn)),
            reply_review_enabled=bool(data.get("replyReview", cur.reply_review_enabled)),
            auto_checkpoints_enabled=bool(data.get("autoCheckpoints", cur.auto_checkpoints_enabled)),
            theme=new_theme,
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
        # 主题切换始终从主窗口右上角扩散（与顶栏切换按钮同一条视觉路线）。
        ok = self._commit_preferences(updated, theme_changed=theme_changed, theme_origin=None)
        if ok and "noProxy" in data:
            self._save_no_proxy(str(data.get("noProxy") or ""))
        return (True, "") if ok else (False, "保存偏好设置失败")

    @Slot(str)
    def savePreferences(self, payload_json: str) -> None:
        self._apply_preferences_payload(payload_json)

    @Slot(str, result=str)
    def savePreferencesWithAck(self, payload_json: str) -> str:
        ok, err = self._apply_preferences_payload(payload_json)
        return json.dumps({"ok": ok, "error": err}, ensure_ascii=False)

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

    @Slot(str, str, result=str)
    def deleteMemoryNote(self, scope: str, filename: str) -> str:
        clean_scope = "user" if str(scope) == "user" else "project"
        clean_name = str(filename or "").strip()
        if not clean_name:
            return json.dumps({"ok": False, "error": "无效的记忆文件名"}, ensure_ascii=False)
        try:
            self._memory_manager().apply([{
                "action": "delete",
                "level": clean_scope,
                "filename": clean_name,
            }])
        except Exception as exc:
            return json.dumps({"ok": False, "error": f"删除记忆失败：{exc}"}, ensure_ascii=False)
        return json.dumps({"ok": True, "memoryNotes": self._build_memory_notes()}, ensure_ascii=False)

    @Slot(result=str)
    def clearProjectMemory(self) -> str:
        try:
            self._memory_manager().clear("project")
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

    # ── Provider Quotas ─────────────────────────────────────────────────

    def _usage_projects_for_quota(self) -> list[tuple[Path, str]]:
        try:
            from codepulse.desktop.shell.desktop_usage import collect_usage_projects

            items = collect_usage_projects(self._window)
            if items:
                return items
        except Exception:
            _LOG.debug("收集全部用量项目失败，回退到当前项目", exc_info=True)
        proj = getattr(self._window, "project", None)
        if proj:
            p = Path(proj)
            return [(p, p.name or str(p))]
        return []

    def _quota_enabled(self) -> bool:
        prefs = getattr(self._window, "preferences", None)
        return bool(getattr(prefs, "provider_quota_enabled", False))

    def _invalidate_quota_if_loaded(
        self,
        provider_id: str | None = None,
        *,
        extra_rate_limit_keys: tuple[str, ...] | list[str] = (),
    ) -> None:
        """Invalidate in-memory quota cache only when the plugin is on or module already loaded."""
        if not self._quota_enabled() and "codepulse.provider_quota" not in sys.modules:
            return
        from codepulse.provider_quota import invalidate_quota_cache

        invalidate_quota_cache(provider_id, extra_rate_limit_keys=extra_rate_limit_keys)

    def _build_provider_quotas_state(
        self,
        provider_rows: list[dict[str, Any]],
        *,
        enabled_override: bool | None = None,
    ) -> dict[str, dict[str, Any]]:
        enabled = self._quota_enabled() if enabled_override is None else bool(enabled_override)
        if not enabled:
            return {}
        try:
            from codepulse.provider_quota import build_cached_quota_overview

            cfgs = _quota_configs(self._window, self._provider_groups)
            api_keys = {
                str(grp["id"]): self._resolve_quota_api_key(grp, cfgs[str(grp["id"])][0])
                for grp in self._provider_groups
                if grp.get("items")
            }
            return build_cached_quota_overview(
                provider_rows,
                provider_cfgs=cfgs,
                api_keys=api_keys,
                project=self._usage_projects_for_quota(),
            )
        except Exception:
            _LOG.debug("构建提供商额度快照失败", exc_info=True)
            return {}

    def _provider_group_by_id(self, provider_id: str) -> dict[str, Any] | None:
        pid = str(provider_id or "").strip()
        if not pid:
            return None
        for grp in self._provider_groups:
            if grp.get("id") == pid:
                return grp
        return None

    @staticmethod
    def _resolve_quota_api_key(grp: dict[str, Any], first: Any) -> str:
        """Return an expanded runtime API key for quota queries (never literal ``${ENV_VAR}``)."""
        expanded = str(getattr(first, "api_key", "") or "").strip()
        if expanded and not expanded.startswith("${"):
            return expanded
        raw_key = str(grp.get("raw_key") or expanded or "").strip()
        if not raw_key:
            return ""
        if raw_key.startswith("${"):
            try:
                return str(_expand_api_key(raw_key, 0) or "").strip()
            except ConfigError:
                return ""
        return raw_key

    def _spawn_quota_query(self, grp: dict[str, Any], *, force: bool, req_id: str,
                           refresh_started: float | None = None) -> None:
        if not self._quota_enabled():
            return
        group_id = str(grp.get("id") or "")
        items = grp.get("items") or []
        if not items:
            payload = {
                "providerId": group_id,
                "status": "error",
                "source": "none",
                "headline": "配置为空",
                "detail": "该提供商未配置模型",
                "error": "该提供商未配置模型",
                "checkedAt": time.time(),
                "cached": False,
            }
            self._emit_if_alive(
                self.providerQuotaDone,
                req_id,
                json.dumps(payload, ensure_ascii=False),
            )
            return
        from codepulse.desktop.settings.settings_services import submit_quota_query

        groups = _quota_configs(getattr(self, "_window", None), getattr(self, "_provider_groups", [grp]))
        first = groups.get(group_id, items)[0]
        api_key = self._resolve_quota_api_key(grp, first)
        disabled_ids = self._load_disabled_providers()
        enabled = group_id not in disabled_ids
        provider_key = str(getattr(first, "provider", "") or "")
        protocol = str(getattr(first, "protocol", "openai-compat") or "openai-compat")
        base_url = str(getattr(first, "base_url", "") or "")
        model = str(getattr(first, "model", "") or "")
        projects = self._usage_projects_for_quota()

        def deliver(result):
            if self._quota_enabled():
                self._emit_if_alive(self.providerQuotaDone, req_id, json.dumps(result, ensure_ascii=False))

        submit_quota_query(
            group_id, deliver, refresh_started=refresh_started,
            provider_key=provider_key, protocol=protocol, base_url=base_url,
            api_key=api_key, model=model, enabled=enabled, provider_cfg=list(items),
            groups=groups, project=projects, force=bool(force),
        )

    @Slot(str, bool, str)
    def refreshProviderQuota(self, provider_id: str, force: bool, req_id: str) -> None:
        if not self._quota_enabled():
            return
        if not self._provider_groups:
            self._build_provider_groups()
        grp = self._provider_group_by_id(provider_id)
        if grp is None:
            payload = {
                "providerId": str(provider_id or ""),
                "status": "error",
                "headline": "未找到提供商",
                "detail": "配置可能已被修改",
                "checkedAt": time.time(),
            }
            self._emit_if_alive(self.providerQuotaDone, req_id, json.dumps(payload, ensure_ascii=False))
            return
        self._spawn_quota_query(grp, force=bool(force), req_id=req_id)

    @Slot(bool, str)
    def refreshAllProviderQuotas(self, force: bool, req_id: str) -> None:
        if not self._quota_enabled():
            return
        if not self._provider_groups:
            self._build_provider_groups()
        groups = list(self._provider_groups)
        disabled_ids = self._load_disabled_providers()
        refresh_started = time.monotonic()
        for grp in groups:
            if grp.get("id") in disabled_ids and not force:
                continue
            self._spawn_quota_query(grp, force=bool(force), req_id=req_id, refresh_started=refresh_started)

    @Slot(str, result=str)
    def saveProviderQuotaConfig(self, payload_json: str) -> str:
        if not self._quota_enabled():
            return json.dumps({"ok": False, "error": "提供商额度插件未启用"}, ensure_ascii=False)
        from codepulse.provider_quota import save_provider_quota_config

        try:
            data = json.loads(payload_json or "{}")
            pid = str(data.get("providerId") or "").strip()
            if not pid:
                return json.dumps({"ok": False, "error": "缺少提供商标识"}, ensure_ascii=False)
            save_provider_quota_config(
                pid,
                has_budget="budget" in data,
                budget=data.get("budget") if isinstance(data.get("budget"), dict) else None,
                has_custom_endpoint="customEndpoint" in data,
                custom_endpoint=data.get("customEndpoint") if isinstance(data.get("customEndpoint"), dict) else None,
            )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        except OSError as exc:
            return json.dumps({"ok": False, "error": f"保存失败：{exc}"}, ensure_ascii=False)

        rows = self._build_provider_groups()
        overview = self._build_provider_quotas_state(rows)
        return json.dumps({"ok": True, "providerQuotas": overview}, ensure_ascii=False)

    @Slot(str, result=str)
    def openQuotaConsole(self, url: str) -> str:
        if not self._quota_enabled():
            return json.dumps({"ok": False, "error": "提供商额度插件未启用"}, ensure_ascii=False)
        from urllib.parse import urlsplit
        clean = str(url or "").strip()
        parts = urlsplit(clean)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            return json.dumps({"ok": False, "error": "无效的控制台地址"}, ensure_ascii=False)
        if not QDesktopServices.openUrl(QUrl(clean)):
            return json.dumps({"ok": False, "error": "无法打开控制台，请检查默认浏览器"}, ensure_ascii=False)
        return json.dumps({"ok": True}, ensure_ascii=False)

    @Slot(str, result=str)
    def openQuotaLogin(self, provider_id: str) -> str:
        if not self._quota_enabled():
            return json.dumps({"ok": False, "error": "提供商额度插件未启用"}, ensure_ascii=False)
        if not self._provider_groups:
            self._build_provider_groups()
        grp = self._provider_group_by_id(provider_id)
        if grp is None or not grp.get("items"):
            return json.dumps({"ok": False, "error": "未找到对应模型提供商"}, ensure_ascii=False)
        from codepulse.provider_quota import _console_url_for
        from codepulse.provider_quota_cookie import console_profile_for

        first = _quota_configs(self._window, [grp])[str(grp["id"])][0]
        provider_key = str(getattr(first, "provider", "") or "")
        base_url = str(getattr(first, "base_url", "") or "")
        display_name = str(getattr(first, "display_name", "") or getattr(first, "name", "") or provider_id)
        profile_cfg = console_profile_for(
            provider_key,
            base_url,
            _console_url_for(provider_key, base_url),
        )
        if profile_cfg is None:
            return json.dumps({"ok": False, "error": "未能识别该提供商的控制台地址"}, ensure_ascii=False)
        pid = str(grp["id"])
        open_dialogs = getattr(self, "_open_quota_dialogs", None)
        if not isinstance(open_dialogs, dict):
            open_dialogs = {}
            self._open_quota_dialogs = open_dialogs
        existing = open_dialogs.get(pid)
        if existing is not None and isValid(existing) and not getattr(existing, "_closing", False):
            existing.show()
            existing.raise_()
            existing.activateWindow()
            return json.dumps({"ok": True}, ensure_ascii=False)
        try:
            from codepulse.desktop.settings.desktop_quota_login import QuotaLoginDialog

            dlg = QuotaLoginDialog(
                self._window if profile_cfg.adapter == "scnet_cookie" else self._dialog or self._window,
                provider_id=pid,
                provider_name=display_name,
                profile_cfg=profile_cfg,
                model=str(getattr(first, "model", "") or ""),
            )
            open_dialogs[pid] = dlg
            def _forget(*_args):
                if open_dialogs.get(pid) is dlg:
                    open_dialogs.pop(pid, None)

            dlg.destroyed.connect(_forget)

            def _on_done(done_pid: str) -> None:
                if not isValid(self) or not self._quota_enabled():
                    return
                g = self._provider_group_by_id(done_pid)
                if g is not None:
                    self._spawn_quota_query(g, force=True, req_id=f"qlogin_{int(time.time() * 1000)}")

            dlg.completed.connect(_on_done)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        except Exception as exc:
            _LOG.debug("打开内置登录窗口失败", exc_info=True)
            return json.dumps({"ok": False, "error": f"打开登录窗口失败：{exc}"}, ensure_ascii=False)
        return json.dumps({"ok": True}, ensure_ascii=False)

    def _close_quota_login_dialog(self, provider_id: str, *, clear_profile: bool = False) -> None:
        open_dialogs = getattr(self, "_open_quota_dialogs", None)
        if not isinstance(open_dialogs, dict):
            return
        existing_dlg = open_dialogs.pop(str(provider_id or "").strip(), None)
        if existing_dlg is not None and isValid(existing_dlg):
            try:
                if clear_profile:
                    existing_dlg._clear_profile_on_close = True
                existing_dlg._finalize_close()
                existing_dlg.close()
            except Exception:
                pass

    @Slot(str, result=str)
    def clearQuotaLogin(self, provider_id: str) -> str:
        if not self._quota_enabled():
            return json.dumps({"ok": False, "error": "提供商额度插件未启用"}, ensure_ascii=False)
        pid = str(provider_id or "").strip()
        if not pid:
            return json.dumps({"ok": False, "error": "缺少提供商标识"}, ensure_ascii=False)
        from codepulse.provider_quota import invalidate_quota_cache
        from codepulse.provider_quota_cookie import clear_provider_browser_profile, clear_provider_cookies

        self._close_quota_login_dialog(pid, clear_profile=True)
        clear_provider_cookies(pid)
        clear_provider_browser_profile(pid)
        invalidate_quota_cache(pid)
        rows = self._build_provider_groups()
        overview = self._build_provider_quotas_state(rows)
        return json.dumps({"ok": True, "providerQuotas": overview}, ensure_ascii=False)

    # ── Providers ───────────────────────────────────────────────────────

    @Slot(int, str)
    def testProvider(self, index: int, req_id: str) -> None:
        if not (0 <= index < len(self._provider_groups)):
            self.providerProbeDone.emit(req_id, False, 0, "未找到对应模型提供商")
            return
        group = self._provider_groups[index]
        if group.get("untrusted"):
            self.providerProbeDone.emit(req_id, False, 0, "请先检查并保存项目模型的连接设置。")
            return
        cfg = group["items"][0]
        group_id = group["id"]
        self._spawn_provider_probe(cfg, req_id, group_id=group_id)

    @Slot(str, str, str, result=str)
    def resolveModelMeta(self, provider_key: str, protocol: str, model_id: str) -> str:
        proto = protocol if protocol in {"openai-compat", "openai", "anthropic"} else "openai-compat"
        return json.dumps(_model_meta_dict(str(provider_key or ""), proto, str(model_id or "")), ensure_ascii=False)

    def _resolve_draft_key(self, raw_key: str, idx: int, preset_key: str, endpoint: str, protocol: str) -> tuple[str, dict[str, str]]:
        """Resolve typed/masked/env api_key and preserved headers from an existing group."""
        key = _clean_credential_text(raw_key)
        headers: dict[str, str] = {}
        preset = resolve_provider(preset_key) if preset_key else None
        target = endpoint or (preset.base_url if preset else "") or ""
        if idx < -1 or idx >= len(self._provider_groups):
            raise ConfigError("模型提供商已变更，请刷新后重试。")
        if idx >= 0:
            grp = self._provider_groups[idx]
            first = grp["items"][0]
            previous = first.base_url or ""
            same_route = (not grp.get("untrusted") and first.protocol == protocol
                          and ((not previous and not target and first.provider == preset_key)
                               or same_http_origin(previous, target)))
            reuse = not key or key == grp["masked_key"] or "••••" in key
            if same_route:
                headers = dict(first.headers or {})
                if reuse:
                    key = str(grp["raw_key"] or first.api_key or "")
            elif reuse:
                if (preset.api_key_required if preset else not is_loopback_url(target)):
                    raise ConfigError("连接地址或协议有变化，请重新填写 API Key。")
                key = "local"
        elif "••••" in key:
            raise ConfigError("请填写完整的 API Key。")
        if not key:
            if (preset is not None and preset.api_key_env and os.environ.get(preset.api_key_env, "").strip()
                    and (not endpoint or same_http_origin(preset.base_url or "", target))):
                key = "${" + preset.api_key_env + "}"
        return key, headers

    @staticmethod
    def _validate_url_text(url: str) -> None:
        if url and not _valid_provider_base_url(url):
            raise ConfigError("API 地址需要以 http:// 或 https:// 开头。")

    @staticmethod
    def _parse_token_limit(raw: Any, title: str) -> int | None:
        text = str(raw or "").strip()
        if not text:
            return None
        if not text.isdigit() or int(text) <= 0:
            raise ConfigError(f"{title}必须是正整数（留空表示按模型自动推断）。")
        val = int(text)
        if val > 10_000_000:
            raise ConfigError(f"{title}不能超过 10000000（留空表示按模型自动推断）。")
        return val

    @Slot(str, str)
    def fetchProviderModels(self, draft_json: str, req_id: str) -> None:
        try:
            data = json.loads(draft_json)
            idx = int(data.get("index", -1))
            preset_key = str(data.get("providerKey") or "").strip()
            preset = resolve_provider(preset_key) if preset_key else None
            protocol = preset.protocol if preset is not None else str(data.get("protocol") or "openai-compat")
            if protocol not in {"openai-compat", "openai", "anthropic"}:
                protocol = "openai-compat"
            use_custom_protocol = bool(data.get("useCustomProtocol", False))
            raw_url = _clean_credential_text(str(data.get("url") or ""))
            self._validate_url_text(raw_url)
            if preset is None and not raw_url:
                raise ConfigError("请先填写 API 地址。")
            api_key, headers = self._resolve_draft_key(str(data.get("apiKey") or ""), idx, preset_key, raw_url, protocol)
            key_required = preset.api_key_required if preset is not None else not is_loopback_url(raw_url)
            if not api_key and key_required:
                raise ConfigError("请先填写 API 密钥。")
            endpoint = raw_url or (preset.base_url if preset is not None else None) or None
            if endpoint and not use_custom_protocol:
                endpoint = normalize_base_url(endpoint, protocol=protocol) or None
            expanded_key = _expand_api_key(api_key or "local", 0)
            expanded_headers = {k: _expand_env_refs(v, "headers") for k, v in headers.items()}
            cfg = ProviderConfig(
                name="catalog",
                protocol=protocol,  # type: ignore[arg-type]
                api_key=expanded_key,
                model="",
                base_url=endpoint,
                headers=expanded_headers,
            )
        except (ConfigError, ValueError) as exc:
            self.providerModelsFetched.emit(req_id, False, "[]", str(exc) or "请先填写有效的 API 地址与密钥。")
            return

        def worker() -> None:
            try:
                models = list_provider_models(cfg)
                if not models:
                    raise ConfigError("该接口未返回任何模型，请在下方手动输入模型 ID。")
                payload = [_model_meta_dict(preset_key, protocol, m) for m in models]
            except Exception as exc:
                msg = str(exc) or f"{type(exc).__name__}"
                if cfg.api_key and cfg.api_key != "local":
                    msg = msg.replace(cfg.api_key, "••••")
                self._emit_if_alive(self.providerModelsFetched, req_id, False, "[]", msg[:400])
                return
            self._emit_if_alive(self.providerModelsFetched, req_id, True, json.dumps(payload, ensure_ascii=False), "")

        threading.Thread(target=worker, daemon=True, name="settings-provider-catalog").start()

    @Slot(str, str)
    def testProviderDraft(self, draft_json: str, req_id: str) -> None:
        try:
            data = json.loads(draft_json)
            idx = int(data.get("index", -1))
            preset_key = str(data.get("providerKey") or "").strip()
            preset = resolve_provider(preset_key) if preset_key else None
            name = str(data.get("name") or (preset.label if preset else "test-provider")).strip() or "test-provider"
            protocol = preset.protocol if preset is not None else str(data.get("protocol") or _infer_protocol(str(data.get("url") or ""), name))
            if protocol not in {"openai-compat", "openai", "anthropic"}:
                protocol = "openai-compat"
            use_custom_protocol = bool(data.get("useCustomProtocol", False))
            raw_url = _clean_credential_text(str(data.get("url") or ""))
            self._validate_url_text(raw_url)
            if preset is None and not raw_url:
                raise ConfigError("自定义接入需要填写接口地址")
            api_key, headers = self._resolve_draft_key(str(data.get("apiKey") or ""), idx, preset_key, raw_url, protocol)
            key_required = preset.api_key_required if preset is not None else not is_loopback_url(raw_url)
            if not api_key and key_required:
                raise ConfigError("请填写 API Key（也可以填 ${环境变量名}）")
            if api_key and not api_key.startswith("${") and not _KEY_CHARSET.fullmatch(api_key):
                raise ConfigError("API 密钥只能包含可见 ASCII 字符，请检查是否混入了空格、换行或全角符号。")
            endpoint = raw_url or (preset.base_url if preset is not None else None) or None
            if endpoint and not use_custom_protocol:
                endpoint = normalize_base_url(endpoint, protocol=protocol) or None
            model_id = str(data.get("model") or "").strip()
            if not model_id:
                models = [str(m).strip() for m in (data.get("customModels") or []) if str(m).strip()]
                if models:
                    model_id = models[0]
            if not model_id and preset is not None:
                sugg = suggested_models(preset.key)
                if sugg:
                    model_id = sugg[0]
            if not model_id:
                raise ConfigError("请先填写模型名称，再测试连接。")
            expanded_key = _expand_api_key(api_key or "local", 0)
            expanded_headers = {k: _expand_env_refs(v, "headers") for k, v in headers.items()}
            cfg = ProviderConfig(
                name=name,
                protocol=protocol,  # type: ignore[arg-type]
                api_key=expanded_key,
                model=model_id,
                base_url=endpoint,
                headers=expanded_headers,
                provider=preset_key,
                use_custom_protocol=use_custom_protocol,
            )
        except (ConfigError, ValueError) as exc:
            self.providerProbeDone.emit(req_id, False, 0, str(exc))
            return
        self._spawn_provider_probe(cfg, req_id, group_id=None)

    def _spawn_provider_probe(self, cfg: ProviderConfig, req_id: str, *, group_id: str | None) -> None:
        def worker() -> None:
            started = time.perf_counter()
            try:
                ok, msg = probe_provider(cfg)
            except Exception as exc:
                ok, msg = False, f"{type(exc).__name__}: {exc}"
            ms = max(1, int((time.perf_counter() - started) * 1000))
            clean_msg = str(msg or "")
            if cfg.api_key and cfg.api_key != "local":
                clean_msg = clean_msg.replace(cfg.api_key, "••••")
            title = model_display_name(cfg)
            if ok and group_id:
                with self._state_lock:
                    self._provider_latencies[group_id] = ms
            self._emit_if_alive(
                self.providerProbeDone,
                req_id,
                bool(ok),
                ms,
                f"{title} · {clean_msg[:360]}" if clean_msg else title,
            )

        threading.Thread(target=worker, daemon=True, name="settings-provider-probe").start()

    @Slot(str, result=str)
    def saveProviderFull(self, payload_json: str) -> str:
        """Full 1:1 provider validation & persistence matching ProviderEditor.collect_all()."""
        return self._save_provider(payload_json, legacy=False)

    def _save_provider(self, payload_json: str, *, legacy: bool) -> str:
        try:
            data = json.loads(payload_json)
            if not isinstance(data, dict):
                raise ConfigError("配置格式无效")
            idx = data.get("index", -1)
            if type(idx) is not int or idx < -1 or idx >= len(self._provider_groups):
                raise ConfigError("模型提供商已变更，请刷新后重试。")
            if legacy:
                name = data.get("name")
                if not isinstance(name, str) or not name.strip():
                    raise ConfigError("请填写提供商名称")
                name = name.strip()
                group = self._provider_groups[idx] if idx >= 0 else None
                first = group["items"][0] if group else None
                models = data.get("customModels", [])
                if not isinstance(models, list) or not all(isinstance(model, str) for model in models):
                    raise ConfigError("模型列表格式无效")
                data = {
                    "displayName": name, "origin": data.get("origin"), "url": data.get("url"),
                    "apiKey": data.get("apiKey"), "providerKey": first.provider if first else "",
                    "providerId": group["id"] if group else _slugify_provider_id(
                        name, {g["id"] for g in self._provider_groups}),
                    "protocol": first.protocol if first else _infer_protocol(str(data.get("url") or ""), name),
                    "models": models or ([item.model for item in group["items"]] if group else []),
                    "useCustomProtocol": first.use_custom_protocol if first else False,
                }
            preset_key = str(data.get("providerKey") or "").strip()
            preset = resolve_provider(preset_key) if preset_key else None
            protocol = preset.protocol if preset is not None else str(data.get("protocol") or "openai-compat")
            if protocol not in {"openai-compat", "openai", "anthropic"}:
                raise ConfigError("请确认模型协议。")
            use_custom_protocol = bool(data.get("useCustomProtocol", False))
            raw_url = _clean_credential_text(str(data.get("url") or ""))
            self._validate_url_text(raw_url)
            if preset is None and not raw_url:
                raise ConfigError("自定义接入需要填写接口地址")
            base_url = raw_url or (preset.base_url if preset is not None else None) or None
            if base_url and not use_custom_protocol:
                base_url = normalize_base_url(base_url, protocol=protocol) or None

            api_key, existing_headers = self._resolve_draft_key(str(data.get("apiKey") or ""), idx, preset_key, raw_url, protocol)
            key_required = preset.api_key_required if preset is not None else not is_loopback_url(raw_url)
            if not api_key:
                if key_required:
                    raise ConfigError("请填写 API Key（也可以填 ${环境变量名}）")
                api_key = "local"
            elif not api_key.startswith("${") and not _KEY_CHARSET.fullmatch(api_key):
                raise ConfigError("API 密钥只能包含可见 ASCII 字符，请检查是否混入了空格、换行或全角符号。")

            # Validate env-var expansion before writing anything to disk
            _expand_api_key(api_key, 0)
            for k, v in existing_headers.items():
                _expand_env_refs(v, f"headers.{k}")

            raw_models = data.get("models")
            if not isinstance(raw_models, list) or not raw_models:
                raise ConfigError("请至少添加一个模型。")

            groups = [dict(g, items=list(g["items"])) for g in self._provider_groups]
            is_edit = 0 <= idx < len(groups)
            if is_edit and str(groups[idx].get("origin") or "") == "magpie":
                raise ConfigError("Magpie 提供商由 ~/.codepulse/magpie.yaml 托管，请在 Magpie 中修改或断开。")
            target_origin = (
                str(groups[idx].get("origin") or "user")
                if is_edit
                else ("project" if str(data.get("origin") or "") == "project" else "user")
            )
            existing_items: list[ProviderConfig] = groups[idx]["items"] if is_edit else []
            editing_first: ProviderConfig | None = existing_items[0] if existing_items else None
            others_flat = [cfg for i, g in enumerate(groups) if i != idx for cfg in g["items"]]
            other_conn_ids = {(item.connection_id or item.name) for item in others_flat}
            taken_names = {item.name for item in others_flat}

            raw_custom_id = str(data.get("providerId") or "").strip()
            display_name_in = str(data.get("displayName") or "").strip()
            if preset is not None:
                if editing_first is not None:
                    connection_id = editing_first.connection_id or editing_first.name
                else:
                    connection_id = _slugify_provider_id(preset.key, set(other_conn_ids))
            elif raw_custom_id:
                connection_id = raw_custom_id
            else:
                host = urlsplit(base_url or "").hostname or ""
                connection_id = _slugify_provider_id(host or display_name_in or "custom", set(other_conn_ids))

            legacy_id = editing_first is not None and connection_id == (editing_first.connection_id or editing_first.name)
            if not legacy_id and not re.fullmatch(r"[a-z][a-z0-9._-]*", connection_id):
                raise ConfigError("Provider ID 需以小写字母开头，只能包含字母、数字、点、连字符和下划线。")
            if connection_id in other_conn_ids:
                raise ConfigError("Provider ID 已存在，请更换一个。")

            label = display_name_in or (preset.label if preset is not None else connection_id)
            originals_by_model = {item.model: item for item in existing_items}
            conn_cap_overrides = data.get("capabilityOverrides")
            if not isinstance(conn_cap_overrides, dict):
                conn_cap_overrides = {}
            advanced_changed = bool(data.get("advancedChanged", False))
            raw_efforts = data.get("reasoningEfforts")
            efforts_tuple = (
                tuple(lv for lv in REASONING_LEVELS if lv in raw_efforts)
                if isinstance(raw_efforts, list)
                else None
            )

            seen_models: set[str] = set()
            result_items: list[ProviderConfig] = []
            for m_idx, m_obj in enumerate(raw_models):
                if isinstance(m_obj, str):
                    m_obj = {"id": m_obj}
                if not isinstance(m_obj, dict) or not isinstance(m_obj.get("id"), str):
                    raise ConfigError("模型 ID 必须是文字。")
                model_id = str(m_obj.get("id") or "").strip()
                if not model_id:
                    raise ConfigError("模型 ID 不能为空。")
                if model_id in seen_models:
                    raise ConfigError(f"模型 {model_id} 重复，请移除重复项。")
                seen_models.add(model_id)

                original = originals_by_model.get(model_id)
                base_cfg = original or (
                    editing_first.for_model(model_id)
                    if editing_first is not None
                    else ProviderConfig(
                        name=connection_id,
                        protocol=protocol,  # type: ignore[arg-type]
                        api_key=api_key,
                        model=model_id,
                        base_url=base_url,
                        provider=preset_key,
                        headers=dict(existing_headers),
                    )
                )
                entry_name = original.name if original is not None else (
                    connection_id if m_idx == 0 else f"{connection_id}-{m_idx + 1}"
                )
                if legacy and not is_edit:
                    entry_name = label if len(raw_models) == 1 else f"{label}-{model_id}"
                base_entry_name = entry_name
                suffix = 2
                while entry_name in taken_names:
                    entry_name = f"{base_entry_name}-{suffix}"
                    suffix += 1
                taken_names.add(entry_name)

                default_lbl = model_selector_labels(preset_key, model_id)[1]
                custom_lbl = str(m_obj.get("label") or "").strip()
                stored_lbl = custom_lbl if (custom_lbl and custom_lbl != default_lbl) else ""

                changes: dict[str, Any] = {
                    "name": entry_name,
                    "model": model_id,
                    "protocol": protocol,
                    "api_key": api_key,
                    "headers": dict(existing_headers),
                    "base_url": base_url,
                    "provider": preset_key,
                    "connection_id": connection_id,
                    "display_name": label,
                    "model_label": stored_lbl,
                    "use_custom_protocol": use_custom_protocol,
                    "origin": target_origin,
                    "untrusted": False,
                }
                if protocol != "openai-compat":
                    changes["prompt_cache"] = "auto"

                inferred_caps = resolve_capabilities(protocol, provider=preset_key, model=model_id)
                model_preset = resolve_model(preset_key, model_id)
                if original is None:
                    changes["context_window"] = model_preset.context_window if model_preset else None
                    changes["max_output_tokens"] = model_preset.max_output_tokens if model_preset else None
                    changes["capabilities"] = inferred_caps
                    changes["capabilities_explicit"] = False
                elif original.protocol != protocol or original.provider != preset_key:
                    changes["capabilities"] = inferred_caps

                # Connection-level capability overrides (custom mode)
                if conn_cap_overrides:
                    merged = set(changes.get("capabilities", base_cfg.capabilities))
                    for cap_k, cap_on in conn_cap_overrides.items():
                        if cap_on:
                            merged.add(str(cap_k))
                        else:
                            merged.discard(str(cap_k))
                    changes["capabilities"] = frozenset(merged)
                    changes["capabilities_explicit"] = True

                # Per-model capacity & capability overrides (only when explicitly modified)
                if m_obj.get("contextWindowModified"):
                    changes["context_window"] = self._parse_token_limit(m_obj.get("contextWindow"), "上下文窗口")
                if m_obj.get("maxOutputTokensModified"):
                    changes["max_output_tokens"] = self._parse_token_limit(m_obj.get("maxOutputTokens"), "输出上限")
                if m_obj.get("visionModified") or m_obj.get("thinkingModified"):
                    merged_m = set(changes.get("capabilities", base_cfg.capabilities))
                    if m_obj.get("visionModified"):
                        if m_obj.get("vision"):
                            merged_m.add("vision")
                        else:
                            merged_m.discard("vision")
                    if m_obj.get("thinkingModified"):
                        if m_obj.get("thinking"):
                            merged_m.add("thinking")
                        else:
                            merged_m.discard("thinking")
                    changes["capabilities"] = frozenset(merged_m)
                    changes["capabilities_explicit"] = True

                if advanced_changed and efforts_tuple is not None:
                    changes["reasoning_efforts"] = efforts_tuple
                if m_obj.get("reasoningDialectModified"):
                    raw_dialect = str(m_obj.get("reasoningDialect") or "").strip().lower()
                    if raw_dialect in ("", "auto"):
                        changes["reasoning_dialect"] = ""
                    elif raw_dialect == "effort":
                        changes["reasoning_dialect"] = "effort"
                    elif raw_dialect == "budget":
                        if protocol != "openai-compat":
                            raise ConfigError(f"模型 {model_id} 的 thinking_budget 方言仅适用于 openai-compat 协议。")
                        changes["reasoning_dialect"] = "budget"
                    else:
                        raise ConfigError(f"模型 {model_id} 的推理方言 {raw_dialect!r} 无效。")
                if m_obj.get("reasoningEffortsModified"):
                    raw_m_eff = m_obj.get("reasoningEfforts") or ()
                    changes["reasoning_efforts"] = tuple(
                        lv for lv in REASONING_LEVELS if lv in raw_m_eff
                    )
                if protocol != "openai-compat" and changes.get("reasoning_dialect", base_cfg.reasoning_dialect) == "budget":
                    changes["reasoning_dialect"] = ""

                updated = replace(base_cfg, **changes)
                if (
                    updated.context_window is not None
                    and updated.max_output_tokens is not None
                    and updated.max_output_tokens > updated.context_window
                ):
                    raise ConfigError(
                        f"模型 {model_id} 的输出上限（{updated.max_output_tokens}）"
                        f"不能大于上下文窗口（{updated.context_window}）。"
                    )
                if updated.thinking is False and not can_disable_thinking(updated):
                    raise ConfigError(f"模型 {model_id} 不支持关闭思考，请选择使用模型默认或开启。")
                result_items.append(updated)

            old_connection_id = str(groups[idx].get("id") or "") if is_edit else ""
            if is_edit:
                groups[idx] = {**groups[idx], "id": connection_id, "items": result_items, "raw_key": api_key, "origin": target_origin, "untrusted": False}
            else:
                groups.append({"id": connection_id, "items": result_items, "raw_key": api_key, "origin": target_origin, "untrusted": False})

            ok, err = self._persist_all_provider_groups(groups, origins=(target_origin,))
            if not ok:
                raise ConfigError(err)
        except (ConfigError, ValueError, TypeError, OverflowError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

        self._invalidate_quota_if_loaded(connection_id)
        if old_connection_id and old_connection_id != connection_id:
            self._invalidate_quota_if_loaded(old_connection_id)
        rows = self._build_provider_groups()
        overview = self._build_provider_quotas_state(rows)
        return json.dumps({"ok": True, "providers": rows, "providerQuotas": overview}, ensure_ascii=False)

    def _persist_all_provider_groups(
        self,
        groups: list[dict[str, Any]],
        *,
        origins: tuple[str, ...] | None = None,
    ) -> tuple[bool, str]:
        """Persist non-managed provider groups back to their own origin files.

        - Entries with ``origin="magpie"`` are never written into ``config.yaml``.
        - ``origins`` restricts disk writes to the layer(s) actually touched by an
          add / edit / delete action so editing a user provider never modifies or
          creates a project ``.codepulse/config.yaml`` (and vice versa).
        """
        w = self._window
        total_remaining = sum(len(grp.get("items") or ()) for grp in groups)
        if total_remaining == 0:
            return False, "请至少保留一个模型提供商"

        target_origins = list(dict.fromkeys(origins)) if origins else ["user", "project"]
        writes = {}
        versions = {}
        try:
            for origin in target_origins:
                if origin == "magpie":
                    continue
                if origin not in {"user", "project"}:
                    origin = "user"
                path = self._provider_file_for_origin(origin)
                flat = [cfg for grp in groups if (grp.get("origin") or "user") == origin
                        for cfg in grp["items"]]
                original = [cfg for grp in self._provider_groups if (grp.get("origin") or "user") == origin
                            for cfg in grp["items"]]
                if not flat and not original and not path.is_file():
                    continue
                if path not in self._provider_versions:
                    return False, "模型配置来源已改变，请重新打开设置后再保存。"
                versions[path] = config_version(path)
                writes[path] = (original, flat)

            with provider_write_guard(versions):
                for path in writes:
                    if self._provider_versions[path] is None or self._provider_version(path) != self._provider_versions[path]:
                        return False, "模型配置已被其他窗口或程序修改，请重新打开设置后再保存。"
                for path, (original, flat) in writes.items():
                    save_providers(
                        w.project, flat,
                        user_config=getattr(w, "user_config_path", None),
                        expected_version=versions[path], config_path=path,
                        trust_path=getattr(w, "config_trust_path", None),
                        allow_empty=not flat, original_providers=original,
                    )
                    self._provider_versions[path] = self._provider_version(path)
            w._reload_model_config()
            if getattr(w, "_model_config_watch", None) is not None:
                w._model_config_watch.reset()
        except (OSError, ConfigError, ValueError) as exc:
            return False, str(exc)
        return True, ""

    def _credential_for_entries(self, entries: list[ProviderConfig]) -> str | None:
        """Preserve `${ENV_VAR}` placeholder when opening an existing provider in ProviderEditor."""
        if not entries or any(c.untrusted for c in entries):
            return None
        try:
            origin = str(getattr(entries[0], "origin", "") or "user")
            if origin == "magpie":
                return None
            path = self._provider_file_for_origin(origin)
            if not path.is_file():
                return None
            data = read_mapping(path)
            for raw in data.get("providers") or ():
                if isinstance(raw, dict) and (raw.get("name") or raw.get("use")) == entries[0].name:
                    value = raw.get("api_key", "")
                    if isinstance(value, str) and "$" in value and os.path.expandvars(value) == entries[0].api_key:
                        return value
        except Exception:
            pass
        return None

    @Slot(int)
    def openProviderEditor(self, index: int) -> None:
        """Open the full native ProviderEditorPanel (presets, protocols, /models picker, per-model caps)."""
        QTimer.singleShot(0, self, lambda idx=int(index): self._open_native_provider_editor(idx))

    def _open_native_provider_editor(self, index: int) -> None:
        if not self._alive or not isValid(self._dialog):
            return
        existing_dlg = self._provider_dialog
        if existing_dlg is not None and isValid(existing_dlg) and existing_dlg.isVisible():
            existing_dlg.raise_()
            existing_dlg.activateWindow()
            return

        from codepulse.desktop.settings.desktop_provider_editor import ProviderEditorPanel
        from codepulse.desktop.settings.desktop_settings_style import (
            bind_crisp_surfaces,
            finish_surface,
            style_combo_popups,
        )
        from codepulse.glass.dialog import GlassDialog

        self._build_provider_groups()
        is_edit = 0 <= index < len(self._provider_groups)
        editing_entries: list[ProviderConfig] = (
            list(self._provider_groups[index]["items"]) if is_edit else []
        )
        all_existing: list[ProviderConfig] = []
        for grp in self._provider_groups:
            all_existing.extend(grp["items"])
        credential = self._credential_for_entries(editing_entries)

        dlg = GlassDialog(self._dialog, acrylic=False)
        dlg.setObjectName("settingsProviderEditorDialog")
        dlg.corner_radius = 14
        dlg.setWindowTitle("编辑模型提供商" if is_edit else "添加模型提供商")
        dlg.setModal(True)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(1, 1, 1, 1)
        outer.setSpacing(0)

        header = QFrame(dlg)
        header.setObjectName("settingsTitleBar")
        header.setFixedHeight(44)
        hbox = QHBoxLayout(header)
        hbox.setContentsMargins(20, 0, 12, 0)
        title_lbl = QLabel("编辑模型提供商" if is_edit else "添加模型提供商", header)
        title_lbl.setObjectName("settingsSectionLabel")
        hbox.addWidget(title_lbl, 1)
        close_btn = QPushButton("×", header)
        close_btn.setObjectName("settingsClose")
        close_btn.setFixedSize(28, 28)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setToolTip("关闭 · Esc")
        close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close_btn.clicked.connect(dlg.reject)
        hbox.addWidget(close_btn, 0)
        outer.addWidget(header)

        scroll = QScrollArea(dlg)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(scroll, 1)

        host = QWidget()
        host_layout = QVBoxLayout(host)
        host_layout.setContentsMargins(14, 10, 14, 14)
        host_layout.setSpacing(0)
        scroll.setWidget(host)

        saved_flag = [False]

        def _on_save(entries: list[ProviderConfig]) -> bool:
            groups = [dict(g, items=list(g["items"])) for g in self._provider_groups]
            if is_edit and str(groups[index].get("origin") or "") == "magpie":
                panel.editor._status.setText("Magpie 提供商由 ~/.codepulse/magpie.yaml 托管，请在 Magpie 中修改或断开。")
                return False
            target_origin = str(groups[index].get("origin") or "user") if is_edit else "user"
            tagged_entries = [replace(e, origin=target_origin, untrusted=False) for e in entries]
            if is_edit:
                if tagged_entries:
                    conn_id = tagged_entries[0].connection_id or tagged_entries[0].name
                    groups[index] = {**groups[index], "id": conn_id, "items": tagged_entries, "origin": target_origin, "untrusted": False}
                else:
                    if len(groups) <= 1:
                        panel.editor._status.setText("至少要保留一个模型提供商。")
                        return False
                    groups.pop(index)
            else:
                if not tagged_entries:
                    panel.editor._status.setText("请至少添加一个模型。")
                    return False
                conn_id = tagged_entries[0].connection_id or tagged_entries[0].name
                groups.append({"id": conn_id, "items": tagged_entries, "origin": target_origin, "untrusted": False})
            ok, err = self._persist_all_provider_groups(groups, origins=(target_origin,))
            if not ok:
                panel.editor._status.setText("尚未保存 · " + err)
                return False
            saved_flag[0] = True
            self.push_external_providers()
            self.stateToast.emit("已更新模型提供商" if is_edit else "已添加模型提供商", "ok")
            return True

        def _on_close():
            if isValid(dlg) and dlg.isVisible():
                dlg.accept() if saved_flag[0] else dlg.reject()

        panel = ProviderEditorPanel(
            host,
            existing=all_existing,
            editing=editing_entries,
            credential=credential,
            on_save=_on_save,
            on_close=_on_close,
        )
        host_layout.addWidget(panel)

        finish_surface(dlg, sheet=True)
        style_combo_popups(dlg)
        bind_crisp_surfaces(dlg)
        dlg.set_responsive_size(640, 660, scale_ui_px=False, min_floor_w=420, min_floor_h=380)

        def _on_dlg_finished(_result):
            if self._provider_dialog is dlg:
                self._provider_dialog = None
            if isValid(panel):
                panel.editor._autosave.stop()

        dlg.finished.connect(_on_dlg_finished)
        self._provider_dialog = dlg
        dlg.open()
        panel.open()

    @Slot(str, result=str)
    def saveProvider(self, payload_json: str) -> str:
        """Accept the original form fields through the same checks as the full editor."""
        return self._save_provider(payload_json, legacy=True)

    @Slot(int, bool, result=str)
    def toggleProvider(self, index: int, enabled: bool) -> str:
        if not (0 <= index < len(self._provider_groups)):
            return json.dumps({"ok": False, "error": "未找到对应的模型提供商"}, ensure_ascii=False)
        if enabled and self._provider_groups[index].get("untrusted"):
            return json.dumps({"ok": False, "error": "请先检查并保存项目模型的连接设置。"}, ensure_ascii=False)
        conn_id = str(self._provider_groups[index]["id"])
        disabled = self._load_disabled_providers()
        if enabled:
            disabled.discard(conn_id)
        else:
            disabled.add(conn_id)
        self._save_disabled_providers(disabled)
        self._invalidate_quota_if_loaded(conn_id)
        runtime = getattr(self._window, "_model_runtime", None)
        if runtime is not None and hasattr(runtime, "sync_disabled_providers"):
            runtime.sync_disabled_providers()
        if not enabled:
            self._close_quota_login_dialog(conn_id)
        elif self._quota_enabled():
            from codepulse.desktop.plugins.builtin_quota import resume_scnet_sync

            resume_scnet_sync(self._window)
        rows = self._build_provider_groups()
        overview = self._build_provider_quotas_state(rows)
        return json.dumps({"ok": True, "providers": rows, "providerQuotas": overview}, ensure_ascii=False)

    @Slot(int, result=str)
    def deleteProvider(self, index: int) -> str:
        if not (0 <= index < len(self._provider_groups)):
            return json.dumps({"ok": False, "error": "未找到要删除的提供商"}, ensure_ascii=False)
        removed_grp = self._provider_groups[index]
        removed_origin = str(removed_grp.get("origin") or "user")
        if removed_origin == "magpie":
            return json.dumps({"ok": False, "error": "Magpie 提供商由 ~/.codepulse/magpie.yaml 托管，请在 Magpie 中断开。"}, ensure_ascii=False)
        if len(self._provider_groups) <= 1:
            return json.dumps({"ok": False, "error": "请至少保留一个模型提供商"}, ensure_ascii=False)
        removed_id = str(removed_grp["id"])
        extra_rl_keys = [
            str(getattr(cfg, "name", "") or "")
            for cfg in (removed_grp.get("items") or ())
            if getattr(cfg, "name", "")
        ]
        groups = [dict(g, items=list(g["items"])) for i, g in enumerate(self._provider_groups) if i != index]
        ok, err = self._persist_all_provider_groups(groups, origins=(removed_origin,))
        if not ok:
            return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
        self._close_quota_login_dialog(removed_id, clear_profile=True)
        # Deletion semantics: always purge orphaned quota assets even when the plugin is off
        # so re-adding a provider with the same id/host can never inherit stale cookies or budgets.
        from codepulse.provider_quota import clear_provider_quota_settings
        from codepulse.provider_quota_cookie import clear_provider_browser_profile, clear_provider_cookies

        clear_provider_cookies(removed_id)
        clear_provider_browser_profile(removed_id)
        clear_provider_quota_settings(removed_id)
        self._invalidate_quota_if_loaded(removed_id, extra_rate_limit_keys=extra_rl_keys)
        disabled = self._load_disabled_providers()
        if removed_id in disabled:
            disabled.discard(removed_id)
            self._save_disabled_providers(disabled)
            runtime = getattr(self._window, "_model_runtime", None)
            if runtime is not None and hasattr(runtime, "sync_disabled_providers"):
                runtime.sync_disabled_providers()
        rows = self._build_provider_groups()
        overview = self._build_provider_quotas_state(rows)
        return json.dumps({"ok": True, "providers": rows, "providerQuotas": overview}, ensure_ascii=False)

    # ── ComfyUI ─────────────────────────────────────────────────────────

    def _saved_comfy_auth(self, target: str, media: str = "image") -> tuple[str, str] | None:
        _ip, _vp, img_raw, vid_raw = self._comfyui_paths_and_sections()
        comfy_img = img_raw.get("comfyui") if isinstance(img_raw.get("comfyui"), dict) else {}
        primary = vid_raw if media == "video" else comfy_img
        secondary = comfy_img if media == "video" else vid_raw
        for sec in (primary, secondary):
            if not isinstance(sec, dict) or not same_http_origin(str(sec.get("base_url") or ""), target):
                continue
            auth = comfy_img_mod.connection_auth(sec)
            if auth:
                return auth
        return None

    def _prepare_comfyui_probe(self, raw_url: str) -> tuple[str, dict[str, str]]:
        normalized = _normalize_comfy_url(raw_url)
        clean_base, embedded_auth = comfy_img_mod.split_credentials(normalized)
        clean_base = str(clean_base or "").strip().rstrip("/")
        comfy_img_mod.validate_address(clean_base)
        headers = {"User-Agent": "CodePulse/1.0"}
        auth = embedded_auth or self._saved_comfy_auth(clean_base, "image")
        if auth and auth[0] and auth[1]:
            token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        return clean_base, headers

    @staticmethod
    def _run_comfyui_probe(clean_base: str, headers: dict[str, str]) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            req = Request(f"{clean_base}/system_stats", headers=headers)
            with urlopen(req, timeout=5.0) as resp:
                status = getattr(resp, "status", 200)
                if status >= 400:
                    return {"ok": False, "error": f"ComfyUI 返回状态码 {status}"}
        except (URLError, OSError, ValueError, Exception) as exc:
            return {"ok": False, "error": f"无法连接 ComfyUI：{exc}"}
        ms = max(1, int((time.perf_counter() - started) * 1000))
        return {"ok": True, "ms": ms, "normalizedUrl": clean_base}

    @Slot(str, result=str)
    def testComfyui(self, raw_url: str) -> str:
        try:
            clean_base, headers = self._prepare_comfyui_probe(raw_url)
        except (ConfigError, ValueError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps(self._run_comfyui_probe(clean_base, headers), ensure_ascii=False)

    @Slot(str, str)
    def testComfyuiAsync(self, raw_url: str, req_id: str) -> None:
        try:
            clean_base, headers = self._prepare_comfyui_probe(raw_url)
        except (ConfigError, ValueError) as exc:
            self._emit_if_alive(self.comfyuiProbeDone, req_id, False, 0, "", str(exc))
            return

        def worker() -> None:
            res = self._run_comfyui_probe(clean_base, headers)
            self._emit_if_alive(
                self.comfyuiProbeDone,
                req_id,
                bool(res.get("ok")),
                int(res.get("ms") or 0),
                str(res.get("normalizedUrl") or ""),
                str(res.get("error") or ""),
            )

        threading.Thread(target=worker, daemon=True, name="settings-comfyui-probe").start()

    @staticmethod
    def _build_comfy_image_config(existing_img: Any, comfy_sec: dict[str, Any]) -> ImageGenerationConfig:
        raw = existing_img if isinstance(existing_img, dict) else {}
        base = ImageGenerationConfig()
        raw_timeout = raw.get("timeout", base.timeout)
        timeout = raw_timeout if type(raw_timeout) is int else base.timeout
        return ImageGenerationConfig(
            base_url=str(raw.get("base_url") or base.base_url),
            api_key=str(raw.get("api_key") or ""),
            model=str(raw.get("model") or ""),
            size=str(raw.get("size") or base.size),
            quality=str(raw.get("quality") or ""),
            timeout=timeout,
            backend="comfyui",
            comfyui=comfy_sec,
        )

    def _apply_comfyui_dict(self, data: dict[str, Any]) -> tuple[bool, str]:
        section = str(data.get("section") or "both").strip()
        toggle_only = bool(data.get("toggleOnly", False))
        image_enabled = bool(data.get("imageEnabled", True))
        video_enabled = bool(data.get("videoEnabled", True))

        # 1. Update generate_image / generate_video tool enablement in Preferences
        tools = list(self._preferences.enabled_tools)
        for tool_name, flag in (("generate_image", image_enabled), ("generate_video", video_enabled)):
            if flag and tool_name not in tools:
                tools.append(tool_name)
            elif not flag and tool_name in tools:
                tools.remove(tool_name)
        if not tools:
            return False, "至少保留一项启用的内置工具"
        updated = replace(self._preferences, enabled_tools=tuple(tools))
        if not self._commit_preferences(updated, theme_changed=False):
            return False, "保存工具启用状态失败"
        if toggle_only:
            return True, ""

        # 2. Persist real ComfyUI endpoint / preset / workflow into config.yaml
        w = self._window
        img_path, vid_path, existing_img, existing_vid = self._comfyui_paths_and_sections()
        try:
            if section in {"image", "both"}:
                raw_img_in = str(data.get("imageUrl") or data.get("rawUrl") or "").strip()
                if raw_img_in:
                    norm_img = _normalize_comfy_url(raw_img_in)
                    clean_img, embedded_auth = comfy_img_mod.split_credentials(norm_img)
                    clean_img = str(clean_img or "").strip().rstrip("/")
                    comfy_img_mod.validate_address(clean_img)

                    img_defaults = deepcopy(existing_img) if isinstance(existing_img, dict) else {}
                    comfy_sec = deepcopy(img_defaults.get("comfyui")) if isinstance(img_defaults.get("comfyui"), dict) else {}
                    if not same_http_origin(str(comfy_sec.get("base_url") or ""), clean_img):
                        comfy_sec.pop("auth_user", None)
                        comfy_sec.pop("auth_password", None)
                    image_mode = str(data.get("imageMode") or "").strip()
                    current_img_preset = str(comfy_sec.get("preset") or "best").strip()
                    image_preset = str(data.get("imagePreset") or current_img_preset or "best").strip()
                    if image_preset not in comfyui_presets.IMAGE_PRESETS:
                        image_preset = "best"

                    if image_mode == "preset" or (not image_mode and comfy_sec.get("profile") == comfyui_presets.PROFILE) or (not image_mode and not comfy_sec.get("workflow")):
                        if comfy_sec.get("profile") == comfyui_presets.PROFILE and comfy_sec.get("workflow"):
                            comfy_sec["base_url"] = clean_img
                            if image_preset != current_img_preset:
                                comfy_sec = comfyui_presets.apply_preset(comfy_sec, "image", preset=image_preset)
                        else:
                            preserved_auth = {
                                k: comfy_sec[k]
                                for k in ("auth_user", "auth_password")
                                if comfy_sec.get(k)
                            }
                            comfy_sec = comfyui_presets.profile_settings("image", address=clean_img, preset=image_preset)
                            comfy_sec.update(preserved_auth)
                    else:
                        comfy_sec["base_url"] = clean_img
                    if embedded_auth:
                        comfy_sec.update(comfy_img_mod.auth_fields(embedded_auth))
                    comfy_img_mod.validate_settings(comfy_sec, require_ready=bool(comfy_sec.get("workflow")))
                    save_image_config(
                        img_path,
                        self._build_comfy_image_config(existing_img, comfy_sec),
                        expected=existing_img if isinstance(existing_img, dict) else {},
                        trust_path=getattr(w, "config_trust_path", None),
                    )
                    w._reload_model_config()
                    if getattr(w, "_model_config_watch", None) is not None:
                        w._model_config_watch.reset()

            if section in {"video", "both"}:
                raw_vid_in = str(data.get("videoUrl") or data.get("rawUrl") or "").strip()
                if raw_vid_in:
                    norm_vid = _normalize_comfy_url(raw_vid_in)
                    clean_vid, embedded_auth = comfy_img_mod.split_credentials(norm_vid)
                    clean_vid = str(clean_vid or "").strip().rstrip("/")
                    comfy_img_mod.validate_address(clean_vid)

                    vid_cfg = deepcopy(existing_vid) if isinstance(existing_vid, dict) else {}
                    vid_cfg.pop("workflow_name", None)
                    if not same_http_origin(str(vid_cfg.get("base_url") or ""), clean_vid):
                        vid_cfg.pop("auth_user", None)
                        vid_cfg.pop("auth_password", None)
                    video_mode = str(data.get("videoMode") or "").strip()
                    current_vid_preset = str(vid_cfg.get("preset") or "best").strip()
                    video_preset = str(data.get("videoPreset") or current_vid_preset or "best").strip()
                    if video_preset not in comfyui_presets.VIDEO_PRESETS:
                        video_preset = "best"

                    if video_mode == "preset" or (not video_mode and vid_cfg.get("profile") == comfyui_presets.PROFILE) or (not video_mode and not vid_cfg.get("workflow")):
                        if vid_cfg.get("profile") == comfyui_presets.PROFILE and vid_cfg.get("workflow"):
                            vid_cfg["base_url"] = clean_vid
                            if video_preset != current_vid_preset:
                                vid_cfg = comfyui_presets.apply_preset(vid_cfg, "video", preset=video_preset)
                        else:
                            preserved_auth = {
                                k: vid_cfg[k]
                                for k in ("auth_user", "auth_password")
                                if vid_cfg.get(k)
                            }
                            vid_cfg = comfyui_presets.profile_settings("video", address=clean_vid, preset=video_preset)
                            vid_cfg.update(preserved_auth)
                    else:
                        if not vid_cfg.get("workflow"):
                            return False, "当前选择自定义工作流模式，请先导入 ComfyUI API 工作流 JSON，或改用 MiniMax-H3 内置预设。"
                        vid_cfg["base_url"] = clean_vid
                    if embedded_auth:
                        vid_cfg.update(comfy_img_mod.auth_fields(embedded_auth))
                    save_video_config(
                        vid_path,
                        vid_cfg,
                        expected=existing_vid if isinstance(existing_vid, dict) else {},
                        trust_path=getattr(w, "config_trust_path", None),
                    )
                    if getattr(w, "_model_config_watch", None) is not None:
                        w._model_config_watch.reset()
        except (ConfigError, OSError, ValueError) as exc:
            return False, str(exc)
        return True, ""

    @Slot(str, result=str)
    def saveComfyui(self, payload_json: str) -> str:
        try:
            data = json.loads(payload_json)
            if not isinstance(data, dict):
                return json.dumps({"ok": False, "error": "多模态配置格式无效"}, ensure_ascii=False)
        except ValueError:
            return json.dumps({"ok": False, "error": "多模态配置格式无效"}, ensure_ascii=False)
        ok, err = self._apply_comfyui_dict(data)
        if not ok:
            return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
        return json.dumps({
            "ok": True,
            "comfyui": self._build_comfyui_state(),
            "enabledTools": list(self._preferences.enabled_tools),
        }, ensure_ascii=False)

    @Slot(str, str, result=str)
    def importComfyuiWorkflow(self, media: str, raw_url: str) -> str:
        """Import a real ComfyUI API workflow JSON file for image or video generation."""
        kind = "video" if str(media) == "video" else "image"
        normalized = _normalize_comfy_url(raw_url)
        clean_url, embedded_auth = comfy_img_mod.split_credentials(normalized)
        clean_url = str(clean_url or "").strip().rstrip("/")
        if not clean_url:
            return json.dumps({"ok": False, "error": "请先填写 ComfyUI 服务地址，再导入工作流。"}, ensure_ascii=False)
        try:
            comfy_img_mod.validate_address(clean_url)
        except ConfigError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

        chosen, _ = QFileDialog.getOpenFileName(
            self._dialog,
            "选择 ComfyUI API 工作流",
            "",
            "ComfyUI API 工作流 (*.json);;所有文件 (*)",
        )
        if not chosen:
            return json.dumps({"ok": False, "error": ""}, ensure_ascii=False)

        w = self._window
        img_path, vid_path, existing_img, existing_vid = self._comfyui_paths_and_sections()
        auth = embedded_auth or self._saved_comfy_auth(clean_url, kind)
        try:
            workflow = comfy_img_mod.read_workflow(chosen)
            settings = comfy_img_mod.settings_from_workflow(clean_url, workflow, media=kind, auth=auth)
            if kind == "video":
                save_video_config(
                    vid_path,
                    settings,
                    expected=existing_vid if isinstance(existing_vid, dict) else {},
                    trust_path=getattr(w, "config_trust_path", None),
                )
            else:
                save_image_config(
                    img_path,
                    self._build_comfy_image_config(existing_img, settings),
                    expected=existing_img if isinstance(existing_img, dict) else {},
                    trust_path=getattr(w, "config_trust_path", None),
                )
                w._reload_model_config()
            if getattr(w, "_model_config_watch", None) is not None:
                w._model_config_watch.reset()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({
            "ok": True,
            "comfyui": self._build_comfyui_state(),
            "message": f"已导入并保存{'视频' if kind == 'video' else '图片'}工作流（{len(workflow)} 个节点）",
        }, ensure_ascii=False)

    # ── MCP ─────────────────────────────────────────────────────────────

    def _confirm_mcp_access(self, action: str, name: str, layer: str, kind: str, endpoint: str) -> bool:
        scope = "用户全局" if layer == "user" else "当前项目"
        effect = "此服务可启动本地程序。" if kind == "stdio" else "此服务可向远程地址发送工具请求。"
        shown = _mcp_display_command(kind, endpoint)
        return _confirm_settings_access(self._dialog, f"确认{action} MCP 服务",
                                        f"{scope} · {name}\n{shown}\n\n{effect}请核对来源及配置。")

    @Slot(str, str, bool, result=str)
    def toggleMcp(self, name: str, origin: str, enabled: bool) -> str:
        w = self._window
        layer = mcp_config_layer(origin)
        try:
            expected_file = None
            if enabled:
                path = (user_config_path(getattr(w, "user_config_path", None)) if layer == "user"
                        else Path(w.project) / ".codepulse.yaml")
                expected_file = path.read_bytes()
                item = next((row for row in self._build_mcp_state()
                             if row["name"] == name and row["origin"] == origin), None)
                if item is None or not self._confirm_mcp_access("启用", name, layer, item["type"], item["cmd"]):
                    return json.dumps({"ok": False, "error": "未确认启用 MCP 服务"}, ensure_ascii=False)
            changed = set_mcp_server_enabled(
                w.project,
                name,
                bool(enabled),
                user_config=getattr(w, "user_config_path", None),
                layer=layer,
                expected_file=expected_file,
            )
            if not changed:
                return json.dumps({"ok": False, "error": "配置文件中未找到该服务，可能已被外部修改"}, ensure_ascii=False)
            refresh_window_mcp(w, (name,))
        except (OSError, ValueError, ConfigError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "mcp": self._build_mcp_state()}, ensure_ascii=False)

    @Slot(str, str, str, bool, result=str)
    def toggleMcpTool(self, name: str, origin: str, tool_name: str, enabled: bool) -> str:
        w = self._window
        layer = mcp_config_layer(origin)
        try:
            changed = set_mcp_tool_enabled(
                w.project,
                name,
                tool_name,
                bool(enabled),
                user_config=getattr(w, "user_config_path", None),
                layer=layer,
            )
            if not changed:
                return json.dumps({"ok": False, "error": "配置文件中未找到该 MCP 服务，无法保存工具开关"}, ensure_ascii=False)
            refresh_window_mcp(w, (name,))
        except (OSError, ValueError, ConfigError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "mcp": self._build_mcp_state()}, ensure_ascii=False)

    @Slot(str, result=str)
    def trustMcp(self, name: str) -> str:
        w = self._window
        project_root = Path(w.project).resolve()
        trust_path = getattr(w, "mcp_trust_path", None) or mcp_trust.DEFAULT_TRUST_PATH
        rows = mcp_server_rows(project_root, user_config=getattr(w, "user_config_path", None), trust_path=trust_path)
        row = next((r for r in rows if r["name"] == name), None)
        if row is None:
            return json.dumps({"ok": False, "error": f"未找到 MCP 服务：{name}"}, ensure_ascii=False)
        try:
            cfg = row["config"]
            endpoint = cfg.url if cfg.type == "http" else subprocess.list2cmdline([cfg.command, *cfg.args])
            if not self._confirm_mcp_access("信任", name, "project", cfg.type, endpoint):
                return json.dumps({"ok": False, "error": "未确认信任 MCP 服务"}, ensure_ascii=False)
            remember_trust(trust_path, str(project_root), name, row["fingerprint"])
            refresh_window_mcp(w, (name,))
        except OSError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "mcp": self._build_mcp_state()}, ensure_ascii=False)

    @Slot(str, result=str)
    def upsertMcp(self, payload_json: str) -> str:
        w = self._window
        try:
            data = json.loads(payload_json)
            if not isinstance(data, dict):
                raise ConfigError("MCP 配置格式无效")
            old_name = str(data.get("oldName") or "").strip()
            old_origin = str(data.get("oldOrigin") or "user").strip()
            name = str(data.get("name") or "").strip()
            kind = str(data.get("kind") or "stdio").strip()
            endpoint = str(data.get("endpoint") or "").strip()
            kv = str(data.get("kv") or "")
            layer = mcp_config_layer(old_origin) if old_name else "user"
            if kind not in {"stdio", "http"} or (old_name and old_origin not in {"user", "project"}):
                raise ConfigError("请检查 MCP 服务类型与配置来源")
            definition, _ = self._mcp_definition_for_save(old_name, layer, kind, endpoint, kv)
            if not self._confirm_mcp_access("保存", name, layer, kind, endpoint):
                return json.dumps({"ok": False, "error": "未确认保存 MCP 服务"}, ensure_ascii=False)
            upsert_mcp_server(
                w.project,
                name,
                definition,
                user_config=getattr(w, "user_config_path", None),
                layer=layer,
            )
            if old_name and old_name != name:
                remove_mcp_server(
                    w.project,
                    old_name,
                    user_config=getattr(w, "user_config_path", None),
                    layer=layer,
                )
                refresh_window_mcp(w, (old_name, name))
            else:
                refresh_window_mcp(w, (name,))
            # Project changes require the separate trust action. An unchanged
            # definition keeps its existing fingerprint and approval.
        except (OSError, ValueError, ConfigError, TypeError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "mcp": self._build_mcp_state()}, ensure_ascii=False)

    @Slot(str, str, result=str)
    def removeMcp(self, name: str, origin: str) -> str:
        w = self._window
        layer = mcp_config_layer(origin)
        try:
            removed = remove_mcp_server(
                w.project,
                name,
                user_config=getattr(w, "user_config_path", None),
                layer=layer,
            )
            if not removed:
                return json.dumps({"ok": False, "error": "未能在配置中移除该服务"}, ensure_ascii=False)
            refresh_window_mcp(w, (name,))
        except (OSError, ValueError, ConfigError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "mcp": self._build_mcp_state()}, ensure_ascii=False)

    @Slot(str)
    def probeMcp(self, name: str) -> None:
        w = self._window
        project_root = Path(w.project).resolve()
        trust_path = getattr(w, "mcp_trust_path", None) or mcp_trust.DEFAULT_TRUST_PATH
        rows = mcp_server_rows(project_root, user_config=getattr(w, "user_config_path", None), trust_path=trust_path)
        row = next((r for r in rows if r["name"] == name), None)
        if row is None:
            self.mcpProbeDone.emit(name, False, 0, 0, f"未找到 MCP 服务：{name}")
            return
        cfg = row["config"]
        fingerprint = str(row["fingerprint"] or "")
        disabled_tools = set(getattr(cfg, "disabled_tools", ()) or ())
        catalog_path = resolve_catalog_path(trust_path)

        def worker() -> None:
            started = time.perf_counter()
            try:
                ok, badge_summary, detail = asyncio.run(probe_mcp_server(cfg, project_root, trust_path=trust_path))
            except Exception as exc:
                ok, badge_summary, detail = False, "连接失败", f"{type(exc).__name__}: {exc}"
            ms = max(1, int((time.perf_counter() - started) * 1000))
            tool_count = _parse_tool_count(badge_summary) if ok else 0
            refreshed_tools: list[dict[str, Any]] | None = None
            if ok:
                try:
                    cached = load_cached_tools(project_root, cfg, fingerprint, path=catalog_path)
                    if cached is not None:
                        refreshed_tools = [
                            {
                                "name": str(t.name),
                                "desc": str(getattr(t, "description", "") or ""),
                                "enabled": str(t.name) not in disabled_tools,
                            }
                            for t in cached
                        ]
                        tool_count = len(refreshed_tools)
                except Exception:
                    pass
            with self._state_lock:
                if not self._alive or not isValid(self):
                    return
                try:
                    if refreshed_tools is not None:
                        self.mcpToolsRefreshed.emit(name, json.dumps(refreshed_tools, ensure_ascii=False))
                    self.mcpProbeDone.emit(name, bool(ok), ms, tool_count, str(detail or badge_summary))
                except RuntimeError:
                    pass

        threading.Thread(target=worker, daemon=True, name=f"settings-mcp-probe-{name}").start()

    # ── Permissions & Trust ─────────────────────────────────────────────

    @Slot(result=str)
    def getProjectPolicy(self) -> str:
        return json.dumps({
            **self._build_project_policy(),
            "policyRules": self._build_permission_rules(),
            "configTrusted": self._build_config_trust(),
        }, ensure_ascii=False)

    @Slot(str, str, str, result=str)
    def addPolicyRule(self, effect: str, tool: str, pattern: str) -> str:
        try:
            from codepulse.permission.persist import persist_user_rule

            persist_user_rule(self._user_data_dir(), effect, tool, pattern or "*")
            self._reload_live_permission()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({
            "ok": True,
            "policyRules": self._build_permission_rules(),
            "projectPolicy": self._build_project_policy(),
        }, ensure_ascii=False)

    @Slot(str, str, result=str)
    def removePolicyRule(self, rule_expr: str, effect: str) -> str:
        try:
            from codepulse.permission.persist import remove_user_rule

            removed = remove_user_rule(self._user_data_dir(), rule_expr, effect)
            if not removed:
                return json.dumps({"ok": False, "error": "未找到对应的权限规则"}, ensure_ascii=False)
            self._reload_live_permission()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({
            "ok": True,
            "policyRules": self._build_permission_rules(),
            "projectPolicy": self._build_project_policy(),
        }, ensure_ascii=False)

    @Slot(str, str, str, result=str)
    def removeBroadPolicyRule(self, scope: str, rule_expr: str, effect: str) -> str:
        try:
            from codepulse.permission.persist import remove_scoped_rule
            from codepulse.permission.trust import PolicyTrust

            trust = PolicyTrust(self._window.project, self._user_data_dir()) if scope == "local" else None
            removed = remove_scoped_rule(
                self._window.project,
                scope,
                rule_expr,
                effect,
                user_dir=self._user_data_dir(),
                trust=trust,
            )
            if not removed:
                return json.dumps({"ok": False, "error": "未找到对应的宽授权规则"}, ensure_ascii=False)
            self._reload_live_permission()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({
            "ok": True,
            "policyRules": self._build_permission_rules(),
            "projectPolicy": self._build_project_policy(),
        }, ensure_ascii=False)

    @Slot(result=str)
    def revokeConfigTrust(self) -> str:
        try:
            from codepulse import config_trust

            config_trust.forget_project(getattr(self._window, "config_trust_path", None), self._window.project)
            reload_fn = getattr(self._window, "_reload_model_config", None)
            if callable(reload_fn):
                reload_fn()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "configTrusted": self._build_config_trust()}, ensure_ascii=False)

    @Slot()
    def openNativePolicyReview(self) -> None:
        menu = getattr(self._window, "permission_menu", None)
        if menu is not None and hasattr(menu, "request_policy_review"):
            QTimer.singleShot(0, menu, menu.request_policy_review)

    @Slot(result=str)
    def pickTrustDir(self) -> str:
        chosen = QFileDialog.getExistingDirectory(self._dialog, "选择受信任附加目录", str(self._window.project))
        return json.dumps({"path": chosen or ""}, ensure_ascii=False)

    @Slot(str, result=str)
    def addTrustDir(self, path: str) -> str:
        clean = str(path or "").strip()
        if not clean:
            return json.dumps({"ok": False, "error": "请填写目录路径"}, ensure_ascii=False)
        try:
            from codepulse.permission.persist import persist_local_directory

            if clean.replace("\\", "/").startswith("//") or not _confirm_settings_access(
                    self._dialog, "确认添加受信任目录", f"允许当前项目访问以下本地目录及其内容？\n{clean}"):
                return json.dumps({"ok": False, "error": "未确认添加本地目录"}, ensure_ascii=False)
            persist_local_directory(self._window.project, clean)
            self._reload_live_permission()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "trustDirs": self._build_trust_dirs()}, ensure_ascii=False)

    @Slot(str, result=str)
    def removeTrustDir(self, path: str) -> str:
        try:
            from codepulse.permission.persist import forget_local_directory

            forget_local_directory(self._window.project, str(path or ""))
            self._reload_live_permission()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "trustDirs": self._build_trust_dirs()}, ensure_ascii=False)

    # ── System & Clipboard & Reset ──────────────────────────────────────

    @Slot(str)
    def copyToClipboard(self, text: str) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(str(text or ""))

    @Slot(str)
    def showCopyMenu(self, text: str) -> None:
        chosen = str(text or "")
        if not chosen or not isValid(self._dialog):
            return
        from codepulse.desktop.theme.desktop_menu import rounded_menu

        menu = rounded_menu(self._dialog)
        act_copy = menu.addAction("复制")
        act_copy.triggered.connect(lambda: self.copyToClipboard(chosen))
        menu.exec(QCursor.pos())

    def _allowed_settings_path(self, raw: str) -> Path:
        # Match the two actual settings actions before probing the requested path.
        target = Path(raw).expanduser()
        if (not target.is_absolute() or '..' in target.parts or '\0' in raw
                or str(target).replace('\\', '/').startswith('//')):
            raise ValueError("只能打开设置中的本地配置路径或已登记目录")
        config = Path(self._window._model_config_path()).expanduser()
        if target != config and target not in {Path(item) for item in self._build_trust_dirs()}:
            raise ValueError("路径未在设置中登记")
        for component in (*reversed(target.parents), target):
            if is_link(component):
                raise ValueError("设置路径含符号链接或重解析点")
        resolved = target.resolve(strict=False)
        if str(resolved).replace('\\', '/').startswith('//') or resolved != target:
            raise ValueError("设置路径已改变，请刷新后重试")
        if target != config and not target.is_dir():
            raise ValueError("登记目录已不存在")
        return resolved

    @Slot(str)
    def openPath(self, path_str: str) -> None:
        raw = str(path_str or "").strip()
        if not raw:
            return
        try:
            target = self._allowed_settings_path(raw)
            if os.name == "nt" and target.is_file():
                subprocess.Popen(
                    ["explorer", "/select,", str(target)],
                    env=filtered_environment(),
                )
                return
            open_dir = target if target.is_dir() else target.parent
            if open_dir.exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(open_dir)))
            else:
                self.stateToast.emit(f"路径尚不存在：{raw}", "warn")
        except Exception as exc:
            self.stateError.emit(f"无法打开路径：{exc}")

    @Slot(str, result=str)
    def exportConfigSnapshot(self, json_text: str) -> str:
        try:
            sanitized_text = sanitize_snapshot_json(json_text)
        except ValueError as exc:
            return json.dumps({"ok": False, "error": f"导出格式无效：{exc}"}, ensure_ascii=False)
        default_file = str(Path.home() / "codepulse-settings-snapshot.json")
        target, _ = QFileDialog.getSaveFileName(
            self._dialog,
            "导出配置快照",
            default_file,
            "JSON 文件 (*.json)",
        )
        if not target:
            return json.dumps({"ok": False, "error": ""}, ensure_ascii=False)
        try:
            Path(target).write_text(sanitized_text, encoding="utf-8")
        except OSError as exc:
            return json.dumps({"ok": False, "error": f"导出失败：{exc}"}, ensure_ascii=False)
        return json.dumps({"ok": True, "path": target}, ensure_ascii=False)

    def _mcp_definition_for_save(self, old_name, layer, kind, endpoint, kv, *, importing=False):
        """Resolve placeholders only in the original file, for the exact same transport."""
        w = self._window
        path = (user_config_path(getattr(w, "user_config_path", None)) if layer == "user"
                else Path(w.project).resolve() / ".codepulse.yaml")
        old = _read_mcp_layer(path).get(old_name) if old_name else None
        same = False
        if isinstance(old, dict) and old.get("type") == kind:
            command = (old.get("url") if kind == "http" else
                       subprocess.list2cmdline([old.get("command", ""), *old.get("args", [])]))
            if command and endpoint in (command, _mcp_display_command(kind, command)):
                same = True
                endpoint = command
        if "••••" in endpoint and not same:
            raise ConfigError("MCP 服务地址已变化，请重新填写完整地址或命令。")
        definition = mcp_definition_from_form(kind, endpoint, kv)
        if same and kind == "stdio":
            definition["command"] = old["command"]
            definition["args"] = list(old.get("args", []))
        section = "headers" if kind == "http" else "env"
        previous = old.get(section, {}) if same else {}
        values = definition.get(section, {})
        for key, value in list(values.items()):
            if "••••" not in value:
                continue
            if key in previous:
                # Read the raw YAML value, preserving literal ${ENV_VAR} references.
                values[key] = previous[key]
            elif importing:
                del values[key]
            else:
                raise ConfigError("MCP 连接或字段已变更，请重新填写被遮盖的值。")
        return definition, same

    @Slot(str, result=str)
    def importConfigSnapshot(self, snapshot_json: str) -> str:
        from codepulse.desktop.settings.settings_import import apply_plan, import_plan

        try:
            data, plan = import_plan(snapshot_json)
            if data.get("mcp") or data.get("trustDirs"):
                changes = [f"MCP 服务 · {row.get('name', '')}" for row in data.get("mcp", [])]
                changes.extend(f"受信任目录 · {path}" for path in data.get("trustDirs", []))
                if any(path.replace("\\", "/").startswith("//") for path in data.get("trustDirs", [])):
                    raise ValueError("无法从快照导入网络共享目录")
                if not _confirm_settings_access(self._dialog, "确认导入连接和访问权限",
                                                "这些设置可能启动程序、访问网络或扩大文件访问范围。\n" + "\n".join(changes)):
                    raise ValueError("未确认导入，所有设置均已保留")
            handlers = {
                "preferences": self._import_preferences,
                "shortcuts": self._import_shortcuts,
                "providers": self._import_providers,
                "comfyui": self._import_comfyui,
                "mcp": self._import_mcp,
                "trustDirs": self._import_trust_dirs,
                "policyRules": self._import_rules,
            }
            warnings, results = apply_plan(data, plan, handlers)
        except ValueError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({
            "ok": True, "state": self.build_initial_state(),
            "warnings": warnings, "sections": results,
        }, ensure_ascii=False)

    def _import_preferences(self, data, warnings):
        # Scalar & tool preferences (including noProxy) — block silent security downgrades
        pref_data = dict(data)
        if pref_data.get("perm") == "bypassPermissions" and self._preferences.permission_mode != "bypassPermissions":
            pref_data["perm"] = self._preferences.permission_mode
            warnings.append("安全保护：已忽略快照中的完全访问模式（bypassPermissions），请如需开启则在设置页手动切换")
        if pref_data.get("sandbox") is False and self._preferences.os_sandbox_enabled:
            pref_data["sandbox"] = True
            warnings.append("安全保护：已忽略快照中关闭沙箱的选项，请如需关闭则在设置页手动切换")
        ok_prefs, err_prefs = self._apply_preferences_dict(pref_data)
        if not ok_prefs:
            raise ValueError(err_prefs)

    def _import_shortcuts(self, data, warnings):
        w = self._window
        # Shortcuts
        if isinstance(data.get("shortcuts"), list):
            try:
                settings = getattr(w, "_settings", None)
                save_custom_shortcuts(settings, data["shortcuts"])
                apply_window_shortcuts(w)
            except Exception as exc:
                warnings.append(f"快捷键未应用：{exc}")

    def _import_providers(self, data, warnings):
        w = self._window
        # Providers (preserve real keys ONLY when endpoint/protocol match existing local entry)
        if isinstance(data.get("providers"), list) and data["providers"]:
            existing_rows = self._build_provider_groups()
            existing_groups = list(self._provider_groups)
            by_id = {g["id"]: g for g in existing_groups}
            by_name_url = {
                (str(r.get("name") or ""), str(r.get("url") or "")): existing_groups[i]
                for i, r in enumerate(existing_rows)
            }
            new_groups: list[dict[str, Any]] = []
            disabled_ids: set[str] = set()
            taken_ids: set[str] = set()
            taken_names: set[str] = set()

            for raw_p in data["providers"]:
                if not isinstance(raw_p, dict):
                    continue
                pname = str(raw_p.get("name") or "").strip()
                purl = str(raw_p.get("url") or "").strip() or None
                pid = str(raw_p.get("id") or "").strip()
                matched = by_id.get(pid) or by_name_url.get((pname, purl or ""))
                preset_key = str(raw_p.get("providerKey") or "").strip()
                preset = resolve_provider(preset_key) if preset_key else None
                protocol = str(raw_p.get("protocol") or (preset.protocol if preset else _infer_protocol(purl or "", pname)))
                if protocol not in {"openai-compat", "openai", "anthropic"}:
                    protocol = "openai-compat"
                matched_same_endpoint = False
                if matched is not None and matched.get("items"):
                    prev_first = matched["items"][0]
                    prev_url = normalize_base_url(str(getattr(prev_first, "base_url", "") or ""))
                    curr_url = normalize_base_url(str(purl or ""))
                    prev_proto = str(getattr(prev_first, "protocol", "") or "")
                    matched_same_endpoint = (prev_url == curr_url and prev_proto == protocol)
                raw_key = str(raw_p.get("apiKey") or "").strip()
                if (not raw_key or "••••" in raw_key) and matched is not None:
                    if matched_same_endpoint:
                        use_key = str(matched.get("raw_key") or "")
                    else:
                        warnings.append(
                            f"安全保护：模型提供商「{pname or pid}」地址或协议已变更，未复用本机原 API Key，已跳过"
                        )
                        continue
                elif "••••" in raw_key:
                    warnings.append(f"跳过模型提供商「{pname or pid}」：快照中 API Key 已脱敏且本机无原密钥")
                    continue
                else:
                    use_key = raw_key
                key_required = preset.api_key_required if preset is not None else not is_loopback_url(purl or "")
                if not use_key and key_required:
                    warnings.append(f"跳过模型提供商「{pname or pid}」：缺少 API Key")
                    continue
                if not use_key:
                    use_key = "local"
                conn_id = pid if (pid and pid not in taken_ids) else _slugify_provider_id(pname or preset_key or "custom", set(taken_ids))
                taken_ids.add(conn_id)
                if raw_p.get("enabled") is False:
                    disabled_ids.add(conn_id)

                raw_models = [str(m).strip() for m in (raw_p.get("customModels") or raw_p.get("models") or []) if str(m).strip() and str(m).strip() != "auto-fetched"]
                if not raw_models and matched is not None:
                    raw_models = [str(getattr(c, "model", "")) for c in matched["items"] if getattr(c, "model", "")]
                if not raw_models:
                    warnings.append(f"跳过模型提供商「{pname or conn_id}」：缺少模型列表")
                    continue

                matched_headers = dict(getattr(matched["items"][0], "headers", None) or {}) if (matched and matched_same_endpoint) else {}
                matched_by_model = {str(getattr(c, "model", "")): c for c in (matched["items"] if matched else ())}
                details_by_id = {
                    str(d.get("id") or ""): d
                    for d in (raw_p.get("modelDetails") or [])
                    if isinstance(d, dict) and d.get("id")
                }
                items: list[ProviderConfig] = []
                for m_idx, model_id in enumerate(raw_models):
                    prev_cfg = matched_by_model.get(model_id)
                    entry_name = prev_cfg.name if (prev_cfg is not None and prev_cfg.name not in taken_names) else (
                        conn_id if m_idx == 0 else f"{conn_id}-{m_idx + 1}"
                    )
                    suffix = 2
                    base_entry = entry_name
                    while entry_name in taken_names:
                        entry_name = f"{base_entry}-{suffix}"
                        suffix += 1
                    taken_names.add(entry_name)
                    md = details_by_id.get(model_id, {})
                    cw = None
                    if str(md.get("contextWindow") or "").strip().isdigit():
                        cw = int(str(md["contextWindow"]).strip())
                    elif prev_cfg is not None:
                        cw = getattr(prev_cfg, "context_window", None)
                    mo = None
                    if str(md.get("maxOutputTokens") or "").strip().isdigit():
                        mo = int(str(md["maxOutputTokens"]).strip())
                    elif prev_cfg is not None:
                        mo = getattr(prev_cfg, "max_output_tokens", None)
                    caps = (
                        frozenset(str(c) for c in md["capabilities"])
                        if isinstance(md.get("capabilities"), list) and md["capabilities"]
                        else resolve_capabilities(protocol, provider=preset_key, model=model_id)
                    )
                    items.append(ProviderConfig(
                        name=entry_name,
                        protocol=protocol,  # type: ignore[arg-type]
                        api_key=use_key,
                        model=model_id,
                        base_url=purl,
                        provider=preset_key,
                        headers=dict(matched_headers),
                        connection_id=conn_id,
                        display_name=pname or conn_id,
                        model_label=str(md.get("label") or ""),
                        context_window=cw,
                        max_output_tokens=mo,
                        capabilities=caps,
                        use_custom_protocol=bool(raw_p.get("useCustomProtocol", False)),
                        reasoning_efforts=tuple(
                            lv for lv in REASONING_LEVELS
                            if lv in (raw_p.get("reasoningEfforts") or ())
                        ),
                    ))
                imp_origin = str(raw_p.get("origin") or (matched.get("origin") if matched else "") or "user")
                if imp_origin == "magpie":
                    continue
                if imp_origin not in {"user", "project"}:
                    imp_origin = "user"
                new_groups.append({"id": conn_id, "items": items, "raw_key": use_key, "origin": imp_origin})

            if warnings:
                warnings.append("模型分区未写入，已保留本机全部连接。请补全后重试。")
                return
            if new_groups:
                imp_origins = tuple(dict.fromkeys(str(g.get("origin") or "user") for g in new_groups))
                ok_p, err_p = self._persist_all_provider_groups(new_groups, origins=imp_origins)
                if not ok_p:
                    warnings.append(f"模型提供商保存失败：{err_p}")
                else:
                    self._save_disabled_providers(disabled_ids)
                    runtime = getattr(w, "_model_runtime", None)
                    if runtime is not None and hasattr(runtime, "sync_disabled_providers"):
                        runtime.sync_disabled_providers()

    def _import_comfyui(self, data, warnings):
        # ComfyUI
        if isinstance(data.get("comfyui"), dict):
            ok_c, err_c = self._apply_comfyui_dict({**data["comfyui"], "section": "both"})
            if not ok_c:
                warnings.append(f"ComfyUI 配置未完全导入：{err_c}")

    def _import_mcp(self, data, warnings):
        w = self._window
        # MCP servers + per-tool disabled state
        if isinstance(data.get("mcp"), list):
            for item in data["mcp"]:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                origin = str(item.get("origin") or "user").strip()
                layer = mcp_config_layer(origin)
                try:
                    force_disabled = False
                    if origin != "bundled":
                        kind = "http" if str(item.get("type") or "") == "http" else "stdio"
                        cmd = str(item.get("cmd") or "").strip()
                        raw_kv = str(item.get("kv") or "")
                        if cmd:
                            definition, same_mcp_target = self._mcp_definition_for_save(
                                name, layer, kind, cmd, raw_kv, importing=True)
                            if not same_mcp_target:
                                force_disabled = True
                                definition["enabled"] = False
                                warnings.append(
                                    f"导入的新建或变更的 MCP 服务「{name}」默认停用，请核对后手动启用"
                                )
                            upsert_mcp_server(
                                w.project,
                                name,
                                definition,
                                user_config=getattr(w, "user_config_path", None),
                                layer=layer,
                            )
                    set_mcp_server_enabled(
                        w.project,
                        name,
                        False if force_disabled else bool(item.get("enabled", True)),
                        user_config=getattr(w, "user_config_path", None),
                        layer=layer,
                    )
                    if isinstance(item.get("tools"), list):
                        disabled_tools = [
                            str(t.get("name") or "").strip()
                            for t in item["tools"]
                            if isinstance(t, dict) and t.get("enabled") is False and str(t.get("name") or "").strip()
                        ]
                        set_mcp_disabled_tools(
                            w.project,
                            name,
                            disabled_tools,
                            user_config=getattr(w, "user_config_path", None),
                            layer=layer,
                        )
                    refresh_window_mcp(w, (name,))
                except Exception as exc:
                    warnings.append(f"MCP 服务「{name}」导入失败：{exc}")

    def _import_trust_dirs(self, data, warnings):
        from codepulse.permission.persist import replace_local_directories

        replace_local_directories(self._window.project, data["trustDirs"])
        self._reload_live_permission()

    def _import_rules(self, data, warnings):
        from codepulse.permission.persist import import_user_rules

        skipped = import_user_rules(self._user_data_dir(), data["policyRules"])
        if skipped:
            warnings.append("权限规则未写入，已保留原规则。请手动确认新增的允许规则 " + "、".join(skipped))
            return
        self._reload_live_permission()

    @Slot(result=str)
    def resetPreferences(self) -> str:
        defaults = Preferences()
        cur = self._preferences
        theme_changed = defaults.theme != cur.theme
        updated = replace(
            cur,
            capability_mode=defaults.capability_mode,
            queue_send_mode=defaults.queue_send_mode,
            send_shortcut=defaults.send_shortcut,
            notify_on_complete=defaults.notify_on_complete,
            prevent_sleep_during_turn=defaults.prevent_sleep_during_turn,
            reply_review_enabled=defaults.reply_review_enabled,
            auto_checkpoints_enabled=defaults.auto_checkpoints_enabled,
            theme=defaults.theme,
            chat_font_family=defaults.chat_font_family,
            chat_font_size=defaults.chat_font_size,
            ui_font_size=defaults.ui_font_size,
            code_font_size=defaults.code_font_size,
            code_word_wrap=defaults.code_word_wrap,
            glass_opacity=defaults.glass_opacity,
            wallpaper_effects_enabled=defaults.wallpaper_effects_enabled,
            startup_animation=defaults.startup_animation,
            stream_animation=defaults.stream_animation,
            auto_scroll_chat=defaults.auto_scroll_chat,
            smooth_scroll=defaults.smooth_scroll,
            scrollbar_width=defaults.scrollbar_width,
            show_usage=defaults.show_usage,
            show_thinking=defaults.show_thinking,
            expand_activity_details=defaults.expand_activity_details,
            custom_instructions=defaults.custom_instructions,
            auto_memory_enabled=defaults.auto_memory_enabled,
            default_reasoning_level=defaults.default_reasoning_level,
            auto_compact_enabled=defaults.auto_compact_enabled,
            enabled_tools=defaults.enabled_tools,
            permission_mode=defaults.permission_mode,
            confirm_full_access=defaults.confirm_full_access,
            os_sandbox_enabled=defaults.os_sandbox_enabled,
            terminal_shell=defaults.terminal_shell,
            terminal_scrollback=defaults.terminal_scrollback,
            proxy_url=defaults.proxy_url,
        )
        if not self._commit_preferences(updated, theme_changed=theme_changed):
            return json.dumps({"ok": False, "error": "恢复默认偏好失败"}, ensure_ascii=False)
        settings = getattr(self._window, "_settings", None)
        if settings is not None:
            try:
                settings.remove("shortcuts/custom_json")
                settings.remove("network/no_proxy")
                settings.sync()
            except Exception:
                pass
        self._reset_no_proxy_env()
        apply_window_shortcuts(self._window)
        return json.dumps({"ok": True, "state": self.build_initial_state()}, ensure_ascii=False)

    # ── Account & SSO Profile ───────────────────────────────────────────

    def _account_controller(self):
        getter = getattr(self._window, "account_controller", None)
        return getter() if callable(getter) else None

    def _build_account_state(self) -> dict[str, Any]:
        controller = self._account_controller()
        if controller is None:
            return {
                "signedIn": False,
                "account": None,
                "displayName": "未登录",
                "loggingIn": False,
                "loginState": "idle",
                "statusText": "",
                "lastError": "",
                "serverUrl": "http://127.0.0.1:8765",
                "isLocalServer": True,
                "encryption": "DPAPI + AES-256-GCM",
            }
        return controller.snapshot()

    def push_account_state(self) -> None:
        if not isValid(self):
            return
        try:
            self.accountStateChanged.emit(
                json.dumps(self._build_account_state(), ensure_ascii=False)
            )
        except RuntimeError:
            pass

    def _account_command(self, action, **params):
        from codepulse.desktop.settings.settings_services import account_command
        return json.dumps(account_command(self._account_controller(), action, **params), ensure_ascii=False)

    @Slot(bool, result=str)
    def accountStartLogin(self, switch_account: bool) -> str:
        return self._account_command("login", switch=switch_account)

    @Slot(result=str)
    def accountCancelLogin(self) -> str:
        return self._account_command("cancel")

    @Slot(result=str)
    def accountSignOut(self) -> str:
        return self._account_command("logout")

    @Slot(str, result=str)
    def accountSaveNickname(self, nickname: str) -> str:
        return self._account_command("profile", nickname=str(nickname or "").strip())

    @Slot(result=str)
    def accountPickAvatar(self) -> str:
        controller = self._account_controller()
        if controller is None:
            return json.dumps({"ok": False, "error": "当前窗口未启用账号系统"}, ensure_ascii=False)
        if controller.current_account() is None:
            return json.dumps({"ok": False, "error": "请先登录后再设置头像"}, ensure_ascii=False)
        parent = self._dialog if isValid(self._dialog) else self._window
        path, _ = QFileDialog.getOpenFileName(
            parent,
            "选择头像图片",
            "",
            "图片文件 (*.png *.jpg *.jpeg *.webp)",
        )
        if not path:
            return json.dumps({"ok": False, "canceled": True}, ensure_ascii=False)
        try:
            from codepulse.desktop.settings.desktop_login import avatar_file_to_data_url
            data_url = avatar_file_to_data_url(path)
            return self._account_command("profile", avatar_url=data_url)
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    @Slot(result=str)
    def accountClearAvatar(self) -> str:
        return self._account_command("profile", avatar_url="")

    @Slot(str, result=str)
    def accountSetServerUrl(self, server_url: str) -> str:
        return self._account_command("server", url=server_url)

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
        bridge.shutdown()
        if isValid(page):
            try:
                page.setWebChannel(None)
            except RuntimeError:
                pass
        if isValid(view):
            try:
                view.setPage(None)
            except RuntimeError:
                pass
        if isValid(page):
            page.deleteLater()

    # 窗口关闭后不立刻拆页面：宿主把窗口藏起来缓存复用（见 desktop_glass_account），
    # 真正销毁时再调 `_web_dispose()`，避免每次点「设置」都重建 Chromium 页面与重载 250KB HTML。
    root._web_dispose = _cleanup
    root._web_reusable = True
    QTimer.singleShot(0, view, view.setFocus)
    return root
