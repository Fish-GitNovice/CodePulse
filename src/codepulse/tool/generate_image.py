"""Create one verified local asset through a model API or ComfyUI."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from ..media.comfyui_presets import MAX_STEPS
from ..config import ConfigError
from ..permission.sandbox import PathSandbox
from .base import BaseTool, Result, schema
from ..mutations import BackupError, Operation, backup, run_mutation


class GenerateImage(BaseTool):
    name = "generate_image"
    requires_permission = True
    timeout = 620
    description = (
        "按描述生成一张图片并保存为项目内 PNG/JPEG/WebP 文件，返回实际路径和尺寸。"
        "适合照片、封面、插画等画面性素材，随后在代码中引用返回的本地素材路径。"
        "不适合需要准确文字或精确布局的内容：整页文档、报告、作业页面、多段正文、带数据刻度的图表"
        "都不要用它生成——生图模型画不准中文正文和图表刻度；这类内容用文档工具排版、"
        "用代码按真实数据绘图（matplotlib/SVG）。"
        "使用模型设置中的图片生成模型或 ComfyUI 局域网服务，不要求当前聊天模型具备生图或视觉能力。"
        "启用 MOSS 预设后可传 preset：draft/fast/best/ultra/wide/portrait，默认使用设置中的预设。"
        "预设仅是默认档位；用户指定尺寸或采样步数时传 size、steps，按用户要求覆盖默认值，不必选最接近的档位。"
        "不会覆盖已有文件；未配置时按错误提示说明，不能假称已生成。"
    )
    parameters = schema(["prompt", "path"],
                        prompt="完整的画面描述，包含主体、风格、构图和用途；画面文字只适合少量装饰性字样（标题、招牌），"
                               "多段正文画不准，不要放进画面",
                        path="新图片保存路径，如 public/images/hero.png，必须带 .png/.jpg/.jpeg/.webp 扩展名",
                        size="可选：服务支持的宽x高，如 1536x1024、1280x768、1024x1024，或 auto；"
                             "启用 MOSS 预设时宽高必须为 16 的倍数（横图推荐直接传 preset='wide'，方图可省略 size）")
    parameters["properties"]["preset"] = {
        "type": "string", "enum": ["draft", "fast", "best", "ultra", "wide", "portrait"],
        "description": "可选的 MOSS 图片预设；仅在设置中启用 MOSS 预设后使用，省略时沿用设置。"}
    parameters["properties"]["steps"] = {
        "type": "integer", "minimum": 1, "maximum": MAX_STEPS,
        "description": "可选的 MOSS 采样步数，覆盖设置和默认档位；步数越多通常越慢，按用户要求传。"}

    def __init__(self, cwd: str | Path, sandbox: PathSandbox | None = None, *, config_path: str | Path | None = None) -> None:
        super().__init__(cwd, sandbox)
        self.config_path = config_path
        self.user_config = None
        self.fallback_config = None

    def is_configured(self) -> bool:
        """Return whether an image-generation backend (API or ComfyUI) is configured on disk."""
        from ..media.image_generation import image_config_path, image_config_paths, load_image_config
        try:
            if self.config_path:
                config_path = self.config_path
                fallbacks: list[Path] = []
            else:
                candidates = image_config_paths(self.cwd, user_config=self.user_config,
                                                fallback=self.fallback_config)
                config_path = image_config_path(self.cwd, user_config=self.user_config,
                                                fallback=self.fallback_config)
                fallbacks = [item for item in candidates if item != config_path]
            return bool(load_image_config(config_path, project_root=self.cwd, fallbacks=fallbacks).configured)
        except (ConfigError, OSError, ValueError):
            return False

    async def _execute(self, args: dict[str, Any]) -> Result:
        # 生图是低频重操作，真正的网络栈（image_generation → httpx）推迟到这里：
        # 启动时这个工具只是登记进清单，没必要为它把 httpx 一并拉起来。
        from ..media.image_generation import (ImageGenerationError, encode_image, generate_image,
                                        image_config_path, image_config_paths, load_image_config)
        if not args["prompt"].strip() or len(args["prompt"]) > 32000:
            return Result("图片描述需要为 1–32000 字符。", True, "invalid_arguments")
        path = self.path(args["path"])
        if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
            return Result("图片路径需要以 .png、.jpg、.jpeg 或 .webp 结尾。", True, "invalid_arguments")
        if path.exists():
            return Result("目标文件已存在，请使用新的图片文件名。", True, "file_exists")
        try:
            if self.config_path:
                config_path = self.config_path
                fallbacks: list[Path] = []
            else:
                # 与视频一致：地址缺失时允许顺着候选清单借一条用户配置里的地址。
                candidates = image_config_paths(self.cwd, user_config=self.user_config,
                                                 fallback=self.fallback_config)
                config_path = image_config_path(self.cwd, user_config=self.user_config,
                                                fallback=self.fallback_config)
                fallbacks = [item for item in candidates if item != config_path]
            config = load_image_config(config_path, project_root=self.cwd, fallbacks=fallbacks)
            if not config.configured:
                return Result("尚未配置模型服务。请在设置 → 模型中添加模型，或在「图片生成方式」中填写 ComfyUI 地址并自动配置；也可以手动导入 API 工作流。", True, "image_generation_not_configured")
            options = {key: args[key] for key in ("preset", "steps") if key in args}
            data = await generate_image(config, args["prompt"], size=args.get("size") or None, **options)
            encoded, width, height = await asyncio.to_thread(encode_image, data, path.suffix.lower())
            # Recheck the sandbox after the network wait and publish a complete
            # file exclusively, so another writer's new asset is never replaced.
            path = self.path(args["path"])
            def publish(operation: Any, history: Any) -> None:
                if path.exists():
                    raise FileExistsError(path)
                backup(history, path)
                operation.publish(path, encoded, None, exclusive=True)
            await run_mutation(self.cwd, path, publish)
        except ConfigError as exc:
            return Result(str(exc), True, "image_generation_config_error")
        except ImageGenerationError as exc:
            return Result(str(exc), True, "image_generation_error")
        except FileExistsError:
            return Result("目标文件已存在，请使用新的图片文件名。", True, "file_exists")
        except BackupError as exc:
            return Result(str(exc), True, "backup_error")
        # 生成结果本身就是产物：把「文件已落盘且能按目标格式重新编码」写成证据，
        # 完成度判定才不会把每轮生图都当成「没有核验的操作」。
        verification = {'status': 'passed', 'path': str(path), 'scope': 'generated_asset',
                        'checks': [{'kind': 'file', 'passed': True,
                                    'evidence': {'path': str(path), 'bytes': len(encoded),
                                                 'width': width, 'height': height}}]}
        return Result(json.dumps({"status": "ok", "path": str(path), "width": width, "height": height,
                                  "bytes": len(encoded), "model": config.model if config.backend == "openai" else "ComfyUI workflow",
                                  "backend": config.backend,
                                  "message": "图片已保存。请在前端代码中引用此素材，按项目目录结构确定浏览器路径。"}, ensure_ascii=False),
                      verification=verification)

    @staticmethod
    def _publish(path: Path, data: bytes) -> None:
        Operation().publish(path, data, None, exclusive=True)
