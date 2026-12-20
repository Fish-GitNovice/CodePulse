"""工具协议、参数校验与结构化结果；与任何 LLM SDK 无关。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..mutations import atomic_write, win_long_path
from ..permission.sandbox import PathSandbox, SandboxViolation as SandboxViolation
from ..llm import ImageBlock
from .ctx import resolve_path

DEFAULT_TIMEOUT = 30.0
# 命令类工具的长任务预算。构建 / 测试 / 安装这类命令经常超过 30 秒，被硬超时
# 打断后模型只能把同一条命令拆成多次重跑，每次重跑都多出一整轮模型往返——
# 这是"检查一个项目要跑好几分钟"的主要来源，所以给 bash 单独放宽预算。
DEFAULT_BASH_TIMEOUT = 120.0
MAX_BASH_TIMEOUT = 1800.0
MAX_CONTENT = 256 * 1024
MAX_EDIT_BYTES = 16 * 1024 * 1024
MAX_RESULTS = 100

# ``SandboxViolation`` 定义在 permission/sandbox.py：它是沙箱边界的哨兵异常，
# 由工具层、权限策略层与 Git 运行时共同抛出，放在工具层会让后两者反向依赖工具包。
# 这里保留同名导入，是因为历史调用点（verification / static_preview）从 tool.base 取它。


def truncate(text: str, limit: int = MAX_CONTENT) -> str:
    return text if len(text) <= limit else text[:limit] + "\n[truncated]"


@dataclass
class Result:
    content: str
    is_error: bool = False
    code: str = "ok"
    # Successful read snapshot captured atomically by ReadFile, never serialized.
    file_snapshot: tuple[str, str] | None = field(default=None, repr=False)
    image: ImageBlock | None = field(default=None, repr=False)
    verification: dict[str, Any] | None = field(default=None, repr=False)
    # L0 observability metadata (optional, never alters wire content).
    truncated: bool = field(default=False, repr=False)
    raw_size: int | None = field(default=None, repr=False)
    returned_size: int | None = field(default=None, repr=False)
    archive_path: str = field(default="", repr=False)
    data_version: str = field(default="", repr=False)
    ui_probe: tuple[bool, bool] | None = field(default=None, repr=False, compare=False)

    def to_content(self) -> str:
        """发给模型的统一结果；失败标记在三个协议下均不会丢失。

        成功结果直接给正文：JSON 包装会把换行、引号转义成 ``\\n``、``\\"`` 这类
        两字符序列，代码与多行文本既费 token 也更难读。失败结果保留 JSON 包装——
        chat-completions 没有 is_error 字段，code（如 unknown_tool、timeout）
        要靠它跨协议辨认。
        """
        if not self.is_error and self.code == "ok":
            return self.content
        return json.dumps(
            {"is_error": self.is_error, "code": self.code, "content": self.content},
            ensure_ascii=False,
        )


class Tool(Protocol):
    name: str
    @property
    def description(self) -> str: ...
    parameters: dict[str, Any]
    requires_permission: bool
    read_only: bool

    async def execute(self, args: str | dict[str, Any]) -> Result: ...


def _matches_schema_type(value: Any, kind: str) -> bool:
    if kind == "integer":
        return not isinstance(value, bool) and isinstance(value, int)
    if kind == "number":
        return not isinstance(value, bool) and isinstance(value, (int, float))
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "null":
        return value is None
    if kind == "string":
        return isinstance(value, str)
    return True


_TYPE_LABELS = {
    "integer": "整数",
    "number": "数字",
    "array": "数组",
    "object": "对象",
    "boolean": "布尔值",
    "null": "空值",
    "string": "字符串",
}


class BaseTool:
    name = ""
    description = ""
    parameters: dict[str, Any] = {}
    requires_permission = False  # Interactive approval is enforced by Agent.
    # 只读工具可以在同一轮并发执行；写入和命令工具必须保持串行。
    read_only = False

    def __init__(self, cwd: Path | str, sandbox: PathSandbox | None = None) -> None:
        if sandbox is not None and (cwd == sandbox.root or str(cwd) == str(sandbox.root)):
            self.cwd = sandbox.root
        else:
            self.cwd = Path(cwd).resolve()
        # 与 PermissionEngine 共享实例时，additionalDirectories 在工具层同样生效。
        self.sandbox = sandbox if sandbox is not None else PathSandbox(self.cwd)

    def path(self, value: str) -> Path:
        # ctx cwd（Worktree 隔离副本）优先；没有时原样交给沙箱按项目根解析。
        target = resolve_path(value)
        if not self.sandbox.contains(target):
            raise SandboxViolation(f"{self.sandbox.check(target)}（也可在确认弹窗中允许）")
        return self.sandbox.resolve(target)

    async def execute(self, args: str | dict[str, Any]) -> Result:
        try:
            if isinstance(args, str):
                args = json.loads(args or "{}")
            if not isinstance(args, dict):
                raise ValueError("工具参数必须是 JSON 对象")
            properties = self.parameters.get("properties", {})
            for name in self.parameters.get("required", []):
                if name not in args:
                    raise ValueError(f"缺少必填参数：{name}")
            for name, value in args.items():
                if name not in properties:
                    raise ValueError(f"未知参数：{name}")
                prop_schema = properties[name]
                raw_type = prop_schema.get("type", "string")
                kinds = [str(k) for k in raw_type] if isinstance(raw_type, (list, tuple)) else [str(raw_type)]
                if not any(_matches_schema_type(value, k) for k in kinds):
                    expected = " 或 ".join(_TYPE_LABELS.get(k, k) for k in kinds)
                    raise ValueError(f"{name} 必须是{expected}")
                if not isinstance(value, bool) and isinstance(value, (int, float)) and ("integer" in kinds or "number" in kinds):
                    if value < prop_schema.get("minimum", value) or value > prop_schema.get("maximum", value):
                        raise ValueError(f"{name} 超出允许范围")
            for name in ("path", "command", "pattern"):
                if name in args and isinstance(args[name], str) and not args[name].strip():
                    raise ValueError(f"{name} 不能为空")
            result = await self._execute(args)
            pre_truncate_len = len(result.content)
            if result.raw_size is None:
                result.raw_size = pre_truncate_len
            if pre_truncate_len > MAX_CONTENT:
                result.truncated = True
                raw_content = result.content
                if not result.archive_path:
                    try:
                        from ..agent.context import current_caller
                        caller = current_caller()
                        if caller is not None and getattr(caller[0], "context_manager", None) is not None:
                            rt = caller[0].context_manager.runtime
                            digest = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()[:12]
                            out_path = rt.tool_results_dir / f"raw-{digest}"
                            if not win_long_path(out_path).exists():
                                atomic_write(out_path, raw_content)
                            result.archive_path = str(out_path)
                    except OSError:
                        pass
                result.content = truncate(raw_content)
                if result.archive_path:
                    result.content += f"\n[完整原文已保存至：{result.archive_path}]"
            result.returned_size = len(result.content)
            return result
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            return Result(str(exc), True, "invalid_arguments")
        except SandboxViolation as exc:
            return Result(str(exc), True, "path_outside_project")
        except PermissionError as exc:
            # 其余 PermissionError 是真实 IO/占用错误（Windows 文件锁、AV 扫描），
            # 不是沙箱越界：不该进 execution.py 的"执行前可安全重试"白名单。
            return Result(f"{type(exc).__name__}: {exc}", True, "execution_error")
        except Exception as exc:
            return Result(f"{type(exc).__name__}: {exc}", True, "execution_error")

    async def _execute(self, args: dict[str, Any]) -> Result:
        raise NotImplementedError


def schema(required: list[str], **properties: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {name: {"type": "string", "description": text} for name, text in properties.items()},
        "required": required,
        "additionalProperties": False,
    }
