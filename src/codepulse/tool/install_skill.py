"""InstallSkill：从 URL 拉取 zip 形态的第三方 Skill 装到用户级目录。

写磁盘 + 网络请求，有外部副作用；权限由 PermissionEngine 按 SKILL_TOOLS 统一裁决
（用户确认/拒绝）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Callable, cast

from ..skills import Catalog
from .base import Result

# skills.install 顶层拉 httpx（连着 public_http 的整套传输栈）——TUI 与桌面端的启动链
# 都会构造 InstallSkillTool，而 install_skill 多数会话一次都不会执行。导入压到
# 真正执行安装时，目录计算直接走纯路径（测试若已导入并 monkeypatch 了
# skills.install.default_skills_dir 则仍走它）。


def _default_skills_dir() -> Path:
    mod = sys.modules.get("codepulse.skills.install")
    if mod is not None:
        return cast(Path, mod.default_skills_dir())
    from .. import userdirs

    return userdirs.path("skills")


def _install_from_url(*args: Any, **kwargs: Any) -> Any:
    from ..skills.install import install_from_url

    return install_from_url(*args, **kwargs)


class InstallSkillTool:
    name = "install_skill"
    description = (
        "从 URL 安装一个 zip 形态的 Skill 到 ~/.codepulse/skills/，"
        "安装后自动重载，无需重启。URL 必须直接指向 zip 文件。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "source": {"type": "string", "description": "指向 Skill zip 文件的 http(s) URL"},
            "overwrite": {"type": "boolean", "description": "是否覆盖已存在的同名 Skill（默认 false）"},
        },
        "required": ["source"],
        "additionalProperties": False,
    }
    requires_permission = False
    read_only = False
    is_system = False

    def __init__(self, catalog: Catalog, work_dir: str | Path, on_reload: Callable[[], None] | None = None, *, user_dir: Path | None = None) -> None:
        self.catalog = catalog
        self.work_dir = work_dir
        self.on_reload = on_reload
        self.user_dir = user_dir if user_dir is not None else _default_skills_dir()

    async def execute(self, args: str | dict[str, Any]) -> Result:
        try:
            if isinstance(args, str):
                args = json.loads(args or "{}")
            if not isinstance(args, dict):
                raise ValueError("参数必须是 JSON 对象")
            source = args.get("source")
            if not isinstance(source, str) or not source.strip():
                raise ValueError("参数 source 必须为非空字符串")
            overwrite = args.get("overwrite", False)
            if not isinstance(overwrite, bool):
                raise ValueError("参数 overwrite 必须为布尔值")
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return Result(str(exc), True, "invalid_arguments")
        try:
            skill_name = await _install_from_url(
                source.strip(),
                self.catalog,
                self.work_dir,
                user_dir=self.user_dir,
                on_reload=self.on_reload,
                overwrite=overwrite,
            )
        except (ValueError, OSError) as exc:
            return Result(f"安装失败：{exc}", True, "install_skill_error")
        return Result(f"Skill {skill_name} installed to {self.user_dir / skill_name}；命令与清单已立即可用。")
