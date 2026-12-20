"""Unified model catalogue routing and bounded image generation."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import asdict, dataclass, field
from io import BytesIO
from pathlib import Path
import re
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

import yaml

if TYPE_CHECKING:
    import httpx

from codepulse import config_trust
from codepulse.config import (ConfigChangedError, ConfigError, _atomic_write_text,
                     _config_from_mapping, _expand_env_refs, _guard_secret_write,
                     apply_config_trust, config_version, effective_config_path,
                     project_config_path, user_config_path)

MAX_IMAGE_BYTES = 20 * 1024 * 1024


def __getattr__(name: str):
    if name == "httpx":
        import httpx as mod
        globals()["httpx"] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass(frozen=True)
class ImageGenerationConfig:
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = ""
    size: str = "1024x1024"
    quality: str = ""
    timeout: int = 180
    backend: str = "openai"
    comfyui: dict = field(default_factory=dict)

    @property
    def configured(self):
        if self.backend == "comfyui":
            return bool(self.comfyui.get("base_url") and self.comfyui.get("workflow")
                        and self.comfyui.get("bindings", {}).get("prompt"))
        return bool(self.model.strip() and self.api_key.strip())

    def validate(self, *, require_key=False):
        if self.backend not in {"openai", "comfyui"}:
            raise ConfigError("图片生成方式需要为 openai 或 comfyui。")
        if type(self.timeout) is not int or not 10 <= self.timeout <= 600:
            raise ConfigError("生图超时需在 10–600 秒之间。")
        validate_size(self.size)
        if not isinstance(self.comfyui, dict):
            raise ConfigError("ComfyUI 配置需要为键值映射。")
        if self.backend == "comfyui":
            from .comfyui_image import validate_settings
            validate_settings(self.comfyui, require_ready=require_key)
            return
        try:
            url = urlsplit(self.base_url)
            valid_url = (url.scheme in {"http", "https"} and url.hostname and not url.username
                         and not url.password and not url.query and not url.fragment
                         and (url.port is None or 1 <= url.port <= 65535)
                         and not any(char.isspace() or ord(char) < 32 for char in self.base_url))
        except ValueError:
            valid_url = False
        if not valid_url:
            raise ConfigError("生图 API 地址需要为有效的 http(s) 地址，不能包含凭据、查询参数或片段。")
        if require_key and not self.model.strip():
            raise ConfigError("请填写生图模型 ID。")
        if require_key and not _expand_env_refs(self.api_key, "image_generation.api_key").strip():
            raise ConfigError("请填写生图 API 密钥或 ${环境变量名}。")


MIN_IMAGE_SIDE = 64
MAX_IMAGE_SIDE = 4096
MAX_IMAGE_PIXELS = 40_000_000


def validate_size(size):
    if size == "auto":
        return
    if not isinstance(size, str) or not re.fullmatch(r"[1-9]\d{1,3}x[1-9]\d{1,3}", size):
        raise ConfigError("图片尺寸请填写 宽x高（如 1536x1024），或 auto；需符合服务支持的尺寸。")
    width, height = map(int, size.split("x"))
    if (not MIN_IMAGE_SIDE <= width <= MAX_IMAGE_SIDE
            or not MIN_IMAGE_SIDE <= height <= MAX_IMAGE_SIDE
            or width * height > MAX_IMAGE_PIXELS):
        raise ConfigError(
            f"图片尺寸需在 {MIN_IMAGE_SIDE}x{MIN_IMAGE_SIDE} 至 {MAX_IMAGE_SIDE}x{MAX_IMAGE_SIDE}"
            f"（且总像素不超过 {MAX_IMAGE_PIXELS}）之间，或填写 auto。"
        )


def read_mapping(path):
    try:
        loader = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)
        data = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=loader) if Path(path).exists() else {}
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigError("无法读取图片生成配置，请检查配置文件格式和权限。") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError("配置文件顶层需要为键值映射。")
    return data


class MappingSnapshot:
    """Share parsed configuration only within one settings-page construction.

    Never cache globally: another window or an editor may save a newer file.
    Callers discard the snapshot after construction; save/conflict checks read
    current disk contents as before.
    """

    def __init__(self):
        self._mappings = {}

    def __call__(self, path):
        key = Path(path).absolute()
        if key not in self._mappings:
            self._mappings[key] = read_mapping(key)
        return self._mappings[key]

    def clear(self):
        self._mappings.clear()


def image_config_paths(root, *, user_config=None, fallback=None, scope=None):
    """图片/视频配置的候选文件，按优先级：项目 → 用户 → 显式回退。

    生成工具只在第一个候选里取工作流，地址被信任门忽略时可以顺着这份清单往下
    借一条用户自己写过的地址，而不是让一次生成直接失败。
    """
    from codepulse.model_scope import GLOBAL, normalize
    paths = ([user_config_path(user_config)] if normalize(scope) == GLOBAL
             else [project_config_path(root), user_config_path(user_config)])
    if fallback is not None:
        paths.append(Path(fallback))
    return list(dict.fromkeys(paths))


def image_config_path(root, *, user_config=None, fallback=None, read_config=None, scope=None):
    # Image credentials can be inherited even when chat providers are project-local.
    # 「所有工作区统一」档下聊天清单只看全局文件，图片/视频配置也得跟着走，
    # 否则设置页会出现"聊天模型是全局的、图片模型却是某个项目的"。
    from codepulse.model_scope import GLOBAL, normalize
    candidates = image_config_paths(root, user_config=user_config, fallback=fallback, scope=scope)
    for path in candidates:
        if path.exists():
            data = (read_config or read_mapping)(path)
            rows = data.get("providers", [])
            if "image_generation" in data or any(
                    isinstance(item, dict) and item.get("purpose") == "image"
                    for item in (rows if isinstance(rows, list) else [])):
                return path
    if fallback is not None and not any(path.exists() for path in candidates[:2]):
        return Path(fallback)
    if normalize(scope) == GLOBAL:
        return user_config_path(user_config)
    return effective_config_path(root, user_config=user_config)


def _connection_blocks(path, trust_path=None):
    """一份配置里能提供 ComfyUI 连接的块（视频连接、图片连接），已过信任门。"""
    from codepulse.config import _config_project_root
    data = apply_config_trust(read_mapping(path), path=path, trust_path=trust_path,
                              project_root=_config_project_root(Path(path), None))
    video = data.get("video_generation")
    image = data.get("image_generation")
    comfyui = image.get("comfyui") if isinstance(image, dict) else None
    return [block for block in (video, comfyui) if isinstance(block, dict)]


def borrow_connection(settings, path, fallbacks, *, trust_path=None):
    """settings 缺 ComfyUI 地址时，按 fallbacks 顺序借一条地址与认证。"""
    from .comfyui_image import adopt_connection
    if settings.get("base_url"):
        return False
    for other in fallbacks:
        if Path(other) == Path(path):
            continue
        try:
            blocks = _connection_blocks(other, trust_path)
        except ConfigError:
            continue
        for block in blocks:
            if adopt_connection(settings, block):
                return True
    return False


def _read_trusted_layer(path, *, project_root=None, trust_path=None, dropped=None):
    from codepulse.config import _config_project_root

    target = Path(path)
    if not target.is_file():
        return {}
    data = read_mapping(target)
    root = project_root if project_root is not None else _config_project_root(target, None)
    return apply_config_trust(data, path=target, project_root=root, trust_path=trust_path, dropped=dropped)


def _merge_provider_rows(lower_rows, higher_rows):
    higher_names = {
        str(item.get("name") or item.get("use") or "")
        for item in higher_rows
        if isinstance(item, dict) and (item.get("name") or item.get("use"))
    }
    higher_groups = {
        str(item.get("connection_id") or item.get("name") or item.get("use") or "")
        for item in higher_rows
        if isinstance(item, dict) and (item.get("connection_id") or item.get("name") or item.get("use"))
    }
    merged = [
        item for item in lower_rows
        if isinstance(item, dict)
        and str(item.get("name") or item.get("use") or "") not in higher_names
        and str(item.get("connection_id") or item.get("name") or item.get("use") or "") not in higher_groups
    ]
    merged.extend(item for item in higher_rows if isinstance(item, dict))
    return merged


def load_image_config(path, *, project_root=None, trust_path=None, fallbacks=()):
    dropped = []
    data = read_mapping(path)
    data = apply_config_trust(data, path=path, project_root=project_root,
                              trust_path=trust_path, dropped=dropped)
    raw = data.get("image_generation", {})
    if not isinstance(raw, dict):
        raise ConfigError("image_generation 需要为键值映射。")
    raw = dict(raw)
    rows = data.get("providers", [])
    models = [item for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []
    for other in fallbacks:
        if _same_file(other, path):
            continue
        try:
            other_data = _read_trusted_layer(other, trust_path=trust_path)
        except ConfigError:
            continue
        other_rows = other_data.get("providers", [])
        if isinstance(other_rows, list) and other_rows:
            models = _merge_provider_rows(other_rows, models)
        other_raw = other_data.get("image_generation")
        if isinstance(other_raw, dict):
            # Inherit missing image_generation fields from lower-priority layers
            # (e.g. project config sets size while user config provides backend/provider/comfyui).
            for key, value in other_raw.items():
                if key not in raw:
                    raw[key] = value
                elif key == "comfyui" and isinstance(raw.get("comfyui"), dict) and isinstance(value, dict):
                    merged_comfy = dict(value)
                    merged_comfy.update(raw["comfyui"])
                    raw["comfyui"] = merged_comfy
    comfyui = raw.get("comfyui")
    if isinstance(comfyui, dict) and comfyui.get("workflow") and not comfyui.get("base_url"):
        borrow_connection(comfyui, path, fallbacks, trust_path=trust_path)
        if not comfyui.get("base_url") and any(field.endswith("base_url") for field in dropped):
            # 已经配好工作流却唯独少了地址，多半是信任门拦的：说清楚，别让用户
            # 以为"没配置"而去重填一遍工作流。
            from .comfyui_image import missing_address_error
            raise missing_address_error(path, dropped, purpose="图片生成",
                                        section="image_generation.comfyui")
    # Legacy standalone connections remain usable until explicitly edited.
    # Otherwise every model is eligible without a separate capability switch.
    if raw.get("backend", "openai") != "comfyui" and ("provider" in raw or (models and not raw.get("model"))):
        default = next((item for item in models if item.get("purpose") == "image"), models[0] if models else {})
        selected = raw.get("provider")
        if selected is None:
            selected = default.get("name") or default.get("use")
        if selected is None:
            return ImageGenerationConfig()
        if not isinstance(selected, str):
            raise ConfigError("image_generation.provider 需要为模型标识。")
        item = next((item for item in models if (item.get("name") or item.get("use")) == selected), None)
        if item is None:
            raise ConfigError("所选图片生成模型已被删除，请在设置 → 模型中重新选择。")
        provider = _config_from_mapping({"providers": [item]}).providers[0]
        if provider.protocol == "anthropic":
            raise ConfigError("图片生成模型需要使用兼容图片生成的接口地址。")
        raw = {key: value for key, value in raw.items()
               if key in {"size", "quality", "timeout", "backend", "comfyui"}}
        raw.update(base_url=provider.base_url or "https://api.openai.com/v1",
                   api_key=provider.api_key, model=provider.model)
        if provider.timeout is not None and "timeout" not in raw:
            raw["timeout"] = max(10, min(600, int(provider.timeout)))
    fields = ImageGenerationConfig.__dataclass_fields__
    values = {key: value for key, value in raw.items() if key in fields}
    if "timeout" in values and (type(values["timeout"]) is not int):
        raise ConfigError("image_generation.timeout 需要为整数。")
    if any(not isinstance(value, str) for key, value in values.items() if key not in {"timeout", "comfyui"}):
        raise ConfigError("图片生成的地址、密钥、模型和尺寸需要为字符串。")
    config = ImageGenerationConfig(**values)
    config.validate()
    return config


def save_image_config(path, config, *, expected=None, trust_path=None):
    # Connection fields save independently; a partial connection is not usable
    # until both its model and key are present. Old `enabled` flags are ignored.
    config.validate()
    data = read_mapping(path)
    def comparable(values):
        if isinstance(values, dict) and values.get("backend", "openai") == "openai" and not values.get("comfyui"):
            return {key: value for key, value in values.items() if key not in {"backend", "comfyui"}}
        return values
    if expected is not None and comparable(data.get("image_generation", {})) != comparable(expected):
        raise ConfigChangedError("生图配置已被其他窗口修改，请重新打开设置。")
    before = config_version(path)
    values = asdict(config)
    if config.backend == "openai" and not config.comfyui:
        values.pop("backend")
        values.pop("comfyui")
    original = {**data}
    data["image_generation"] = values
    target = Path(path)
    _guard_secret_write(target, data)
    if (target.parent.name == ".codepulse" and target.name == "config.yaml"
            and not _same_file(target, user_config_path())):
        try:
            config_trust.remember_sections(trust_path, target.parent.parent,
                                           original, data, {"image_generation"})
        except OSError as exc:
            raise ConfigError(f"无法记录项目配置信任：{exc}") from exc
    _atomic_write_text(target, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return before


def _same_file(left, right) -> bool:
    import os
    try:
        return os.path.normcase(str(Path(left).resolve(strict=False))) == os.path.normcase(
            str(Path(right).resolve(strict=False)))
    except (OSError, ValueError, RuntimeError):
        return False


class ImageGenerationError(Exception):
    pass


async def _bounded_image(response, maximum=MAX_IMAGE_BYTES):
    result = bytearray()
    async for chunk in response.aiter_bytes():
        result.extend(chunk)
        if len(result) > maximum:
            raise ImageGenerationError("图片或接口响应超过大小上限。")
    return bytes(result)


async def download_image(url):
    # Generated URLs are untrusted. Pin each public destination and never forward
    # the service's Authorization header to image storage or a redirect target.
    from codepulse.public_http import proxy_url_for
    from codepulse.tool.web import WebError, _PinnedTransport, _public_target

    async def _stream_once(client, target_url):
        async with client.stream("GET", target_url) as response:
            if response.is_redirect and response.headers.get("location"):
                return ("redirect", urljoin(target_url, response.headers["location"]))
            if not response.is_success:
                raise ImageGenerationError(f"下载生成图片失败（HTTP {response.status_code}）。")
            return ("ok", await _bounded_image(response))

    for _ in range(5):
        proxy_fallback = None
        try:
            host, address = await _public_target(url)
        except OSError:
            proxy_fallback = proxy_url_for(url)
            if not proxy_fallback:
                raise
            host = address = ""
        except WebError as exc:
            if "未能解析出任何地址" in str(exc):
                proxy_fallback = proxy_url_for(url)
            if not proxy_fallback:
                raise
            host = address = ""

        if proxy_fallback:
            async with httpx.AsyncClient(proxy=proxy_fallback, trust_env=False,
                                         timeout=30, follow_redirects=False) as client:
                status, payload = await _stream_once(client, url)
        else:
            try:
                async with httpx.AsyncClient(transport=_PinnedTransport(host, address), trust_env=False,
                                             timeout=30, follow_redirects=False) as client:
                    status, payload = await _stream_once(client, url)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                fallback = proxy_url_for(url)
                if not fallback:
                    raise
                async with httpx.AsyncClient(proxy=fallback, trust_env=False,
                                             timeout=30, follow_redirects=False) as proxy_client:
                    status, payload = await _stream_once(proxy_client, url)
        if status == "redirect":
            url = payload
            continue
        return payload
    raise ImageGenerationError("下载图片的重定向次数过多。")


def encode_image(data, suffix):
    """Verify actual pixels and encode to the requested file extension."""
    from PIL import Image, UnidentifiedImageError
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageGenerationError("生成图片超过 20 MiB 上限。")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ImageGenerationError("生成图片的像素数过大。")
            image.load()
            result = BytesIO()
            if suffix in {".jpg", ".jpeg"}:
                if "A" in image.getbands():
                    rgba = image.convert("RGBA")
                    background = Image.new("RGB", image.size, "white")
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    image = background
                else:
                    image = image.convert("RGB")
            image.save(result, format={".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}[suffix])
            encoded = result.getvalue()
            if len(encoded) > MAX_IMAGE_BYTES:
                raise ImageGenerationError("保存后的图片超过 20 MiB 上限。")
            return encoded, image.width, image.height
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ImageGenerationError("服务返回的内容不是有效图片。") from exc


async def generate_image(config, prompt, *, size=None, preset=None, steps=None):
    config.validate(require_key=True)
    if config.backend == "comfyui":
        from .comfyui_image import generate
        return await generate(config, prompt, size=size, preset=preset, steps=steps)
    if preset is not None or steps is not None:
        raise ConfigError("preset / steps 参数需要使用 ComfyUI 的 MOSS 图片工作流。")
    key = _expand_env_refs(config.api_key, "image_generation.api_key").strip()
    payload = {"model": config.model, "prompt": prompt, "n": 1, "size": size or config.size}
    validate_size(payload["size"])
    if config.quality:
        payload["quality"] = config.quality
    endpoint = config.base_url.rstrip("/") + "/images/generations"
    try:
        # No automatic retry: a completed generation may already have been billed.
        async with asyncio.timeout(config.timeout):
            async with httpx.AsyncClient(timeout=config.timeout, follow_redirects=False) as client:
                async with client.stream("POST", endpoint, headers={"Authorization": f"Bearer {key}"}, json=payload) as response:
                    if not response.is_success:
                        # Do not echo response bodies: gateways may include secrets.
                        hint = {401: "请检查生图 API 密钥。", 403: "请检查模型权限。", 404: "请检查生图接口地址和模型 ID。",
                                429: "请求受限或余额不足，请检查服务额度。"}.get(response.status_code, "请检查图片服务状态。")
                        raise ImageGenerationError(f"图片生成失败（HTTP {response.status_code}），{hint}")
                    raw = await _bounded_image(response, MAX_IMAGE_BYTES * 4 // 3 + 65536)
            import json
            try:
                payload = json.loads(raw)
                items = payload.get("data")
                if not isinstance(items, list) or not items or not isinstance(items[0], dict):
                    raise ValueError()
                item = items[0]
                if item.get("b64_json"):
                    data = base64.b64decode(item["b64_json"], validate=True)
                elif isinstance(item.get("url"), str):
                    data = await download_image(item["url"])
                else:
                    raise ValueError()
            except (ValueError, TypeError, AttributeError) as exc:
                raise ImageGenerationError("生图接口未返回有效的图片数据或下载地址。") from exc
            return data
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise ImageGenerationError("图片生成超时；请先检查服务记录，避免重复生成产生额外费用。") from exc
    except httpx.HTTPError as exc:
        raise ImageGenerationError("图片服务连接中断；请检查网络和服务记录后再试。") from exc
