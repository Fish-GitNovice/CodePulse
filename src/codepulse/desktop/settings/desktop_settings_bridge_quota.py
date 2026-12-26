"""Provider quota query, refresh, and web-login slots for :class:`SettingsWebBridge`."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import time
from typing import Any

from PySide6.QtCore import QUrl, Slot

from codepulse.config import ConfigError, _expand_api_key


def _dsw() -> Any:
    mod = sys.modules.get("codepulse.desktop.settings.desktop_settings_web")
    if mod is None:
        from codepulse.desktop.settings import desktop_settings_web as mod
    return mod


class QuotaBridgeMixin:
    # ── Provider Quotas ─────────────────────────────────────────────────

    def _usage_projects_for_quota(self) -> list[tuple[Path, str]]:
        try:
            from codepulse.desktop.shell.desktop_usage import collect_usage_projects

            items = collect_usage_projects(self._window)
            if items:
                return items
        except Exception:
            _dsw()._LOG.debug("收集全部用量项目失败，回退到当前项目", exc_info=True)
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

            cfgs = _dsw()._quota_configs(self._window, self._provider_groups)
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
            _dsw()._LOG.debug("构建提供商额度快照失败", exc_info=True)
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

        groups = _dsw()._quota_configs(getattr(self, "_window", None), getattr(self, "_provider_groups", [grp]))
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
        if not _dsw().QDesktopServices.openUrl(QUrl(clean)):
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

        first = _dsw()._quota_configs(self._window, [grp])[str(grp["id"])][0]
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
        if existing is not None and _dsw().isValid(existing) and not getattr(existing, "_closing", False):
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
                if not _dsw().isValid(self) or not self._quota_enabled():
                    return
                g = self._provider_group_by_id(done_pid)
                if g is not None:
                    self._spawn_quota_query(g, force=True, req_id=f"qlogin_{int(time.time() * 1000)}")

            dlg.completed.connect(_on_done)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        except Exception as exc:
            _dsw()._LOG.debug("打开内置登录窗口失败", exc_info=True)
            return json.dumps({"ok": False, "error": f"打开登录窗口失败：{exc}"}, ensure_ascii=False)
        return json.dumps({"ok": True}, ensure_ascii=False)

    def _close_quota_login_dialog(self, provider_id: str, *, clear_profile: bool = False) -> None:
        open_dialogs = getattr(self, "_open_quota_dialogs", None)
        if not isinstance(open_dialogs, dict):
            return
        existing_dlg = open_dialogs.pop(str(provider_id or "").strip(), None)
        if existing_dlg is not None and _dsw().isValid(existing_dlg):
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



__all__ = ['QuotaBridgeMixin']
