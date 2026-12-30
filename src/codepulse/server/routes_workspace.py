"""Workspace files, Git inspection, and provider settings routes for ``codepulse.server``."""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
from typing import Any

import yaml
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .. import config as cp_config
from ..http_redirects import same_http_origin
from ..mutations import win_long_path
from ..permission.rule import secret_file_name
from ..provider_catalog import is_loopback_url, normalize_base_url, resolve_provider
from ..secret_guard import redact
from .helpers import (
    MAX_DIR_ENTRIES,
    MAX_FILE_READ_BYTES,
    AuthRouteFn,
    GuardFn,
    _API_KEY_CHARSET,
    _SKIP_DIR_NAMES,
    _VALID_PROTOCOLS,
    _display_config_path,
    _file_format,
    _mask_secret,
    _mutate_raw_user_config,
    _read_json_dict,
    _read_raw_user_config,
    _run_git,
    _safe_error_message,
    _safe_error_text,
    _sanitize_target_display,
    _save_text_version,
)
from .state import ServerState


def build_workspace_routes(state: ServerState, guard: GuardFn, auth_route: AuthRouteFn) -> list[Route]:
    """Return file editor, Git status/diff, and masked settings/provider routes."""

    async def list_files_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
            target = state.resolve_sandbox_path(project, request.query_params.get("rel", ""))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not target.is_dir():
            return JSONResponse({"error": "目标不是目录"}, status_code=400)
        entries: list[dict[str, Any]] = []
        truncated = False
        try:
            children = sorted(
                target.iterdir(),
                key=lambda p: (not p.is_dir(), p.name.casefold()),
            )
            for child in children:
                if child.name.startswith(".") or child.name in _SKIP_DIR_NAMES:
                    continue
                if child.is_file() and secret_file_name(str(child)):
                    continue
                if len(entries) >= MAX_DIR_ENTRIES:
                    truncated = True
                    break
                try:
                    resolved = child.resolve()
                    rel_path = resolved.relative_to(project.resolve())
                except ValueError:
                    continue
                if any(part.startswith(".") for part in rel_path.parts) or secret_file_name(str(resolved)):
                    continue
                rel = rel_path.as_posix()
                try:
                    size = resolved.stat().st_size if resolved.is_file() else 0
                except OSError:
                    size = 0
                entries.append({
                    "name": child.name,
                    "rel": rel,
                    "is_dir": child.is_dir(),
                    "size": size,
                    "ext": child.suffix.lower() if child.is_file() else "",
                })
        except OSError as exc:
            return JSONResponse({"error": _safe_error_message("读取目录失败", exc)}, status_code=500)
        return JSONResponse({
            "project": str(project),
            "rel": "" if target == project else target.relative_to(project).as_posix(),
            "entries": entries,
            "truncated": truncated,
        })

    async def read_file_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
            target = state.resolve_sandbox_path(project, request.query_params.get("rel", ""))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        io_target = win_long_path(target)
        if not io_target.is_file():
            return JSONResponse({"error": "文件不存在"}, status_code=404)
        try:
            with io_target.open("rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                raw = fh.read(MAX_FILE_READ_BYTES)
        except OSError as exc:
            return JSONResponse({"error": _safe_error_message("读取文件失败", exc)}, status_code=500)
        if b"\x00" in raw[:4096]:
            return JSONResponse({
                "project": str(project),
                "rel": target.relative_to(project).as_posix(),
                "name": target.name,
                "binary": True,
                "size": size,
                "ext": target.suffix.lower(),
            })
        truncated = size > MAX_FILE_READ_BYTES
        reason = None if truncated else _file_format(raw)[1]
        text, redacted_hits = redact(raw.decode("utf-8-sig", errors="replace"))
        return JSONResponse({
            "read_only_reason": reason,
            "version": None if reason or redacted_hits or truncated else hashlib.sha256(raw).hexdigest(),
            "project": str(project),
            "rel": target.relative_to(project).as_posix(),
            "name": target.name,
            "binary": False,
            "size": size,
            "truncated": size > MAX_FILE_READ_BYTES,
            "ext": target.suffix.lower(),
            "content": text,
            "secrets_redacted": redacted_hits,
        })

    async def write_file_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        rel = body.get("rel")
        if not isinstance(rel, str) or not rel.strip():
            return JSONResponse({"error": "rel 不能为空"}, status_code=400)
        content = body.get("content")
        if not isinstance(content, str):
            return JSONResponse({"error": "content 必须是字符串"}, status_code=400)
        # Preserve the existing explicit write API. NEXT always supplies the
        # revision of the document it actually opened.
        version = body.get("version")
        if "version" in body and (not isinstance(version, str) or not re.fullmatch("[0-9a-f]{64}", version)):
            return JSONResponse({"error": "缺少有效文件版本，请重新打开文件"}, status_code=400)
        try:
            project = state.resolve_project(body.get("project"))
            target = state.resolve_sandbox_path(project, rel)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if target.is_dir():
            return JSONResponse({"error": "目标路径是目录"}, status_code=400)
        try:
            encoded, version = await asyncio.to_thread(_save_text_version, target, content, version)
        except FileExistsError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except OverflowError as exc:
            return JSONResponse({"error": str(exc)}, status_code=413)
        except OSError as exc:
            return JSONResponse({"error": _safe_error_message("保存文件失败", exc)}, status_code=500)
        return JSONResponse({
            "ok": True,
            "rel": target.relative_to(project).as_posix(),
            "size": len(encoded),
            "version": version,
        })

    async def git_status_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        rc, out, err = await asyncio.to_thread(
            _run_git, project, ["-c", "core.quotepath=false", "status", "--porcelain=v1", "-b"],
        )
        if rc != 0:
            return JSONResponse({
                "is_repo": False,
                "branch": "",
                "files": [],
                "error": _safe_error_text(err.strip()) or "非 Git 仓库",
            })
        lines = out.splitlines()
        branch = ""
        files: list[dict[str, Any]] = []
        for idx, line in enumerate(lines):
            if idx == 0 and line.startswith("## "):
                branch = line[3:].strip()
                continue
            if len(line) < 4:
                continue
            status = line[:2].strip() or "?"
            path_part = line[3:].strip().strip('"')
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip('"')
            if secret_file_name(str(project / path_part)):
                continue
            files.append({"path": path_part, "status": status})
        return JSONResponse({"is_repo": True, "branch": branch, "files": files})

    async def git_diff_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
            rel = request.query_params.get("path") or ""
            if rel:
                target = state.resolve_sandbox_path(project, rel)
                rel = target.relative_to(project.resolve()).as_posix()
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        # In an unborn repository --cached compares the index to the
        # empty tree. Also show subsequent unstaged edits to those files.
        head_rc, _, _ = await asyncio.to_thread(_run_git, project, ["rev-parse", "--verify", "HEAD"])
        scopes = [["HEAD"]] if not head_rc else [["--cached"], []]
        chunks = []
        prefix = ["--literal-pathspecs", "-c", "core.quotepath=false", "diff", "--no-ext-diff", "--no-textconv"]
        rc = 0
        err = ""
        for scope in scopes:
            paths = [rel] if rel else []
            if not rel:
                rc, names, err = await asyncio.to_thread(
                    _run_git, project, [*prefix, "--name-only", "-z", *scope],
                )
                if rc:
                    break
                paths = [name for name in names.split("\0") if name and not secret_file_name(str(project / name))]
                if not paths:
                    continue
            rc, chunk, err = await asyncio.to_thread(_run_git, project, [*prefix, *scope, "--", *paths])
            if rc:
                break
            if chunk:
                chunks.append(chunk)
        out = "\n".join(chunks)
        if len(out) > MAX_FILE_READ_BYTES:
            cut = out.rfind("\n", 0, MAX_FILE_READ_BYTES)
            raw_diff = out[:cut] if cut > 0 else out[:MAX_FILE_READ_BYTES]
            diff_truncated = True
        else:
            raw_diff = out
            diff_truncated = False
        safe_diff, redacted_hits = redact(raw_diff)
        return JSONResponse({
            "path": rel,
            "diff": safe_diff,
            "truncated": diff_truncated,
            "secrets_redacted": redacted_hits,
            "error": _safe_error_text(err.strip()) if rc != 0 else "",
        })

    async def get_settings_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        cfg_file = state.config_file_for()
        raw = await asyncio.to_thread(_read_raw_user_config, cfg_file)
        providers_out: list[dict[str, Any]] = []
        for item in raw.get("providers") or []:
            if not isinstance(item, dict):
                continue
            key_val = item.get("api_key") or ""
            providers_out.append({
                "name": str(item.get("name") or ""),
                "display_name": str(item.get("display_name") or ""),
                "model": str(item.get("model") or ""),
                "protocol": str(item.get("protocol") or ""),
                "base_url": _sanitize_target_display(item.get("base_url") or ""),
                "use": str(item.get("use") or ""),
                "api_key_set": bool(str(key_val).strip()),
                "api_key_masked": _mask_secret(key_val),
            })
        mcp_out: list[dict[str, Any]] = []
        raw_mcp = raw.get("mcp_servers")
        if isinstance(raw_mcp, dict):
            for name, cfg in raw_mcp.items():
                if not isinstance(cfg, dict):
                    continue
                mcp_out.append({
                    "name": str(name),
                    "type": str(cfg.get("type") or ("http" if cfg.get("url") else "stdio")),
                    "enabled": bool(cfg.get("enabled", True)),
                    "target": _sanitize_target_display(cfg.get("url") or cfg.get("command") or ""),
                })
        elif isinstance(raw_mcp, list):
            for cfg in raw_mcp:
                if not isinstance(cfg, dict):
                    continue
                mcp_out.append({
                    "name": str(cfg.get("name") or ""),
                    "type": str(cfg.get("type") or ("http" if cfg.get("url") else "stdio")),
                    "enabled": bool(cfg.get("enabled", True)),
                    "target": _sanitize_target_display(cfg.get("url") or cfg.get("command") or ""),
                })
        return JSONResponse({
            "config_path": _display_config_path(cfg_file),
            "providers": providers_out,
            "mcp_servers": mcp_out,
        })

    async def upsert_provider_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        name = str(body.get("name") or "").strip()
        model = str(body.get("model") or "").strip()
        if not name or not model:
            return JSONResponse({"error": "name 和 model 不能为空"}, status_code=400)
        protocol = str(body.get("protocol") or "").strip().lower()
        if protocol and protocol not in _VALID_PROTOCOLS:
            return JSONResponse({"error": "protocol 必须是 anthropic / openai / openai-compat 之一"}, status_code=400)
        has_base_url = "base_url" in body
        base_url = str(body.get("base_url") or "").strip() if has_base_url else ""
        if base_url and not cp_config._valid_provider_base_url(base_url):
            return JSONResponse({"error": "base_url 必须是不含账号密码和控制字符的 http(s) 地址"}, status_code=400)
        display_name = str(body.get("display_name") or "").strip()
        api_key = str(body.get("api_key") or "").strip()
        if "•" in api_key:
            return JSONResponse({"error": "API 密钥不能包含脱敏圆点（•），留空可保留原密钥或请填写真实密钥"}, status_code=400)
        if api_key and not api_key.startswith("${") and not _API_KEY_CHARSET.fullmatch(api_key):
            return JSONResponse({"error": "API 密钥只能包含可见 ASCII 字符，请检查是否混入了空格、换行或全角符号"}, status_code=400)

        def _do_upsert(raw: dict[str, Any]) -> tuple[bool, str | None]:
            providers = raw.get("providers")
            if not isinstance(providers, list):
                providers = []
            existing = next(
                (p for p in providers if isinstance(p, dict) and str(p.get("name") or p.get("use") or "") == name),
                None,
            )
            if existing is None:
                preset = resolve_provider(name)
                eff_proto = protocol or (preset.protocol if preset is not None else "")
                if not eff_proto:
                    return False, "新增提供商需要填写 protocol（openai-compat / openai / anthropic）"
                norm_url = normalize_base_url(base_url, protocol=eff_proto) if base_url else ""
                target_url = norm_url or (preset.base_url if preset is not None else "") or ""
                key_required = preset.api_key_required if preset is not None else not is_loopback_url(target_url)
                has_preset_env = bool(
                    preset is not None
                    and preset.api_key_env
                    and os.environ.get(preset.api_key_env, "").strip()
                )
                if not api_key and key_required and not has_preset_env:
                    return False, "新增提供商需要填写 api_key（或 ${环境变量名}）"
                entry: dict[str, Any] = {"model": model}
                if preset is not None:
                    entry["use"] = preset.key
                    if name != preset.key:
                        entry["name"] = name
                    if protocol and protocol != preset.protocol:
                        entry["protocol"] = protocol
                else:
                    entry["name"] = name
                    entry["protocol"] = eff_proto
                if display_name:
                    entry["display_name"] = display_name
                if norm_url and (preset is None or norm_url != (preset.base_url or "")):
                    entry["base_url"] = norm_url
                if api_key:
                    entry["api_key"] = api_key
                elif not key_required:
                    entry["api_key"] = "local"
                providers.append(entry)
            else:
                preset = resolve_provider(str(existing.get("use") or ""))
                prev_proto = str(existing.get("protocol") or (preset.protocol if preset is not None else "") or "")
                eff_proto = protocol or prev_proto
                prev_raw_url = str(existing.get("base_url") or "")
                prev_target = prev_raw_url or (preset.base_url if preset is not None else "") or ""
                next_raw_url = base_url if has_base_url else prev_raw_url
                if next_raw_url and not existing.get("use_custom_protocol"):
                    next_norm_url = normalize_base_url(next_raw_url, protocol=eff_proto or "openai-compat")
                else:
                    next_norm_url = next_raw_url
                next_target = next_norm_url or (preset.base_url if preset is not None else "") or ""
                same_route = (
                    (eff_proto == prev_proto)
                    and ((not prev_target and not next_target) or same_http_origin(prev_target, next_target))
                )
                if not api_key and not same_route:
                    key_required = preset.api_key_required if preset is not None else not is_loopback_url(next_target)
                    if key_required:
                        return False, "连接地址或协议已变更，请重新填写 API Key"
                existing["model"] = model
                if display_name:
                    existing["display_name"] = display_name
                if protocol:
                    existing["protocol"] = protocol
                if has_base_url:
                    if next_norm_url:
                        existing["base_url"] = next_norm_url
                    else:
                        existing.pop("base_url", None)
                # Preserve existing secret when user leaves api_key empty on the same route.
                if api_key:
                    existing["api_key"] = api_key
            raw["providers"] = providers
            return True, None

        cfg_file = state.config_file_for()
        try:
            err_msg = await asyncio.to_thread(_mutate_raw_user_config, cfg_file, _do_upsert)
        except (yaml.YAMLError, ValueError, OSError):
            return JSONResponse({"ok": False, "error": "配置无法读取或保存，请检查原文件后重试"}, status_code=409)
        if err_msg:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400)
        return JSONResponse({"ok": True, "name": name, "model": model})

    async def delete_provider_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        name = request.path_params["name"]

        def _do_delete(raw: dict[str, Any]) -> tuple[bool, bool]:
            providers = raw.get("providers")
            if not isinstance(providers, list):
                return False, False
            new_list = [
                p for p in providers
                if not (isinstance(p, dict) and str(p.get("name") or p.get("use") or "") == name)
            ]
            if len(new_list) == len(providers):
                return False, False
            raw["providers"] = new_list
            return True, True

        cfg_file = state.config_file_for()
        try:
            found = await asyncio.to_thread(_mutate_raw_user_config, cfg_file, _do_delete)
        except (yaml.YAMLError, ValueError, OSError):
            return JSONResponse({"ok": False, "error": "配置无法读取或保存，请检查原文件后重试"}, status_code=409)
        if not found:
            return JSONResponse({"ok": False, "error": "provider 不存在"}, status_code=404)
        return JSONResponse({"ok": True, "name": name})

    return [
        Route("/api/files", auth_route(list_files_endpoint), methods=["GET"]),
        Route("/api/files/content", auth_route(read_file_endpoint), methods=["GET"]),
        Route("/api/files/content", auth_route(write_file_endpoint), methods=["PUT"]),
        Route("/api/git/status", auth_route(git_status_endpoint), methods=["GET"]),
        Route("/api/git/diff", auth_route(git_diff_endpoint), methods=["GET"]),
        Route("/api/settings", auth_route(get_settings_endpoint), methods=["GET"]),
        Route("/api/settings/provider", auth_route(upsert_provider_endpoint), methods=["POST"]),
        Route("/api/settings/provider/{name}", auth_route(delete_provider_endpoint), methods=["DELETE"]),
    ]
