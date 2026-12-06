"""Generate and publish one video through a configured remote ComfyUI workflow."""
import json
from pathlib import Path
from typing import Any

from ..media.comfyui_presets import MAX_COMFY_TIMEOUT, MAX_STEPS
from ..config import ConfigError
from ..mutations import BackupError, backup, run_mutation
from ..permission.sandbox import PathSandbox
from .base import BaseTool, Result, schema


class GenerateVideo(BaseTool):
    name = "generate_video"
    requires_permission = True
    timeout = MAX_COMFY_TIMEOUT + 20
    description = (
        "按描述使用设置中的远程 ComfyUI 视频工作流生成并保存一段真实视频。"
        "与生图共用 ComfyUI 服务，聊天模型无需自身支持视频生成。"
        "用户指定秒数时必须传 duration_seconds（如5秒传5），不能只写在提示词里或省略。"
        "工具按工作流帧率调整生成帧数（含按秒数推导帧数的表达式节点）、裁剪模型补齐帧并核验实际时长；未指定才沿用工作流。"
        "分辨率和参考图默认沿用视频工作流。"
        "启用 MiniMax 预设后可传 preset=draft/fast/best/cinema，audio=auto/on/off；best 默认5秒无音频。"
        "预设只是默认档位，用户指定尺寸、步数、时长、声音时用 size、steps、duration_seconds、audio 覆盖，不必套用固定档位。"
        "支持 MP4/WebM/MKV；最终扩展名跟随远程实际容器，返回真实本地路径。"
        "不覆盖已有文件；未配置时说明需要配置视频工作流，超时不得盲目重试。"
        "失败信息已区分配置、地址、连接和远端任务四类，按提示处理即可，不要自己去改配置文件或手写脚本直连 ComfyUI。"
        "生成一段视频通常要几分钟，等待期间不要重复提交。"
    )
    parameters = schema(["prompt", "path"], prompt="完整视频描述，包括主体动作、镜头运动、场景和风格",
                        path="新视频路径，如 public/videos/intro.mp4；扩展名自动匹配实际输出容器",
                        size="可选：已映射的宽x高，或 auto 沿用工作流；不改变帧数或时长")
    parameters["properties"]["duration_seconds"] = {
        "type": "integer", "minimum": 1, "maximum": 60,
        "description": "用户指定的视频时长，单位秒；例如用户说5秒必须传5。未指定时省略，沿用工作流。"}
    parameters["properties"]["preset"] = {
        "type": "string", "enum": ["draft", "fast", "best", "cinema"],
        "description": "可选的 MiniMax 视频预设，仅在设置中启用 MiniMax 预设后使用。"}
    parameters["properties"]["audio"] = {
        "type": "string", "enum": ["auto", "on", "off"],
        "description": "MiniMax 预设的音频：auto 跟随预设，on 生成声音，off 不生成声音。"}
    parameters["properties"]["steps"] = {
        "type": "integer", "minimum": 1, "maximum": MAX_STEPS,
        "description": "可选的 MiniMax 采样步数，覆盖设置和默认档位，按用户要求传；步数越多通常越慢。"}

    def __init__(self, cwd: str | Path, sandbox: PathSandbox | None = None, *, config_path: str | Path | None = None) -> None:
        super().__init__(cwd, sandbox)
        self.config_path = config_path
        self.user_config = None
        self.fallback_config = None
        self.trust_path = None

    async def _execute(self, args: dict[str, Any]) -> Result:
        # 与生图同理：视频生成是低频重操作，ComfyUI 客户端与 httpx 只在真正
        # 调用时加载，不让一个登记动作拖慢启动。
        from ..media.comfyui_video import (VIDEO_SUFFIXES, generate_video, load_video_config,
                                     requested_duration, video_config_path, video_config_paths,
                                     video_duration)
        from ..media.image_generation import ImageGenerationError
        if not args["prompt"].strip() or len(args["prompt"]) > 32000:
            return Result("视频描述需要为 1–32000 字符。", True, "invalid_arguments")
        path = self.path(args["path"])
        if path.suffix.lower() not in VIDEO_SUFFIXES:
            return Result("视频路径需要以 .mp4、.webm 或 .mkv 结尾。", True, "invalid_arguments")
        # Avoid a costly remote job if any of its possible container paths exists.
        if any(path.with_suffix(suffix).exists() for suffix in VIDEO_SUFFIXES):
            return Result("目标视频文件名已存在，请使用新的文件名。", True, "file_exists")
        try:
            if self.config_path:
                config_path = self.config_path
                fallbacks: list[Path] = []
            else:
                # 工作流留在主配置里；地址被信任门忽略时，允许顺着候选清单借一条
                # 用户自己写过的地址，别让第一次调用就死在「没有地址」上。
                candidates = video_config_paths(self.cwd, user_config=self.user_config,
                                                fallback=self.fallback_config)
                config_path = video_config_path(self.cwd, user_config=self.user_config,
                                                fallback=self.fallback_config)
                fallbacks = [item for item in candidates if item != config_path]
            settings = load_video_config(config_path, project_root=self.cwd,
                                         trust_path=self.trust_path, fallbacks=fallbacks)
            if not settings.get("workflow"):
                return Result("尚未配置视频工作流。请到设置 → 模型 → 视频生成，沿用 ComfyUI 地址并自动读取最近成功的视频工作流，或导入 API 工作流 JSON。", True, "video_generation_not_configured")
            duration = requested_duration(args["prompt"], args.get("duration_seconds"))
            options = {key: args[key] for key in ("preset", "audio", "steps") if key in args}
            data, suffix = await generate_video(settings, args["prompt"], size=args.get("size") or None,
                                                 duration_seconds=duration, **options)
            # Re-resolve after the network wait, including the actual container suffix.
            path = self.path(str(path.with_suffix(suffix)))
            def publish(operation: Any, history: Any) -> None:
                if path.exists():
                    raise FileExistsError(path)
                backup(history, path)
                operation.publish(path, data, None, exclusive=True)
            await run_mutation(self.cwd, path, publish)
        except ConfigError as exc:
            return Result(str(exc), True, "video_generation_config_error")
        except ImageGenerationError as exc:
            return Result(str(exc), True, "video_generation_error")
        except FileExistsError:
            return Result("目标文件已存在，请使用新的视频文件名。", True, "file_exists")
        except BackupError as exc:
            return Result(str(exc), True, "backup_error")
        duration_seconds = video_duration(data, suffix)
        # 同上：文件已保存、容器能读出时长，就是这一轮的成果证据。
        verification = {'status': 'passed', 'path': str(path), 'scope': 'generated_asset',
                        'checks': [{'kind': 'file', 'passed': True,
                                    'evidence': {'path': str(path), 'bytes': len(data),
                                                 'duration_seconds': duration_seconds}}]}
        return Result(json.dumps({"status": "ok", "path": str(path), "bytes": len(data),
                                  "duration_seconds": duration_seconds,
                                  "format": suffix.lstrip("."), "backend": "comfyui",
                                  "message": "视频已保存，可从产物卡片打开预览或所在文件夹。"}, ensure_ascii=False),
                      verification=verification)
