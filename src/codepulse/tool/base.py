"""工具协议、参数校验与结构化结果；与任何 LLM SDK 无关。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..permission.sandbox import PathSandbox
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


class SandboxViolation(PermissionError):
    """沙箱/权限边界的哨兵异常。

    ``BaseTool.path`` 对项目外路径抛出它；权限策略类拒绝（verification、
    static_preview）也用它保持 ``path_outside_project`` 分类。必须与
    ``PermissionError`` 区分开：Windows 上文件被占用（WinError 32/5）抛的
    也是 ``PermissionError``，那是真实 IO 错误，标成"路径在项目外"会把
    模型引向换路径重试，而它其实应该等文件释放。
    """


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
    verification: dict | None = field(default=None, repr=False)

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
    description: str
    parameters: dict[str, Any]
    requires_permission: bool
    read_only: bool

    async def execute(self, args: str | dict[str, Any]) -> Result: ...


class BaseTool:
    name = ""
    description = ""
    parameters: dict[str, Any] = {}
    requires_permission = False  # Interactive approval is enforced by Agent.
    # 只读工具可以在同一轮并发执行；写入和命令工具必须保持串行。
    read_only = False

    def __init__(self, cwd: Path | str, sandbox: PathSandbox | None = None) -> None:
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
                kind = properties[name].get("type", "string")
                if kind == "integer":
                    if isinstance(value, bool) or not isinstance(value, int):
                        raise ValueError(f"{name} 必须是整数")
                    if value < properties[name].get("minimum", value) or value > properties[name].get("maximum", value):
                        raise ValueError(f"{name} 超出允许范围")
                elif kind == 'array':
                    if not isinstance(value, list):
                        raise ValueError(f'{name} 必须是数组')
                elif kind == 'object':
                    if not isinstance(value, dict):
                        raise ValueError(f'{name} 必须是对象')
                elif kind == 'boolean':
                    # 注意 bool 是 int 的子类：这里必须判 bool 类型本身，
                    # 不能用排除 int 的写法，否则 True/False 会被误拒。
                    if not isinstance(value, bool):
                        raise ValueError(f'{name} 必须是布尔值')
                elif not isinstance(value, str):
                    raise ValueError(f"{name} 必须是字符串")
            for name in ("path", "command", "pattern"):
                if name in args and not args[name].strip():
                    raise ValueError(f"{name} 不能为空")
            result = await self._execute(args)
            result.content = truncate(result.content)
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
