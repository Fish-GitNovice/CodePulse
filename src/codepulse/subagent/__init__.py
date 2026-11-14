"""SubAgent 角色定义：把「子 Agent 是谁、能用什么工具、按什么权限跑」变成声明式配置。

一条链路的四个环节：

* `Definition` —— 一个角色的完整定义（工具白黑名单、模型、最大轮次、权限模式）
* `parse_definition` —— Markdown + YAML frontmatter 解析与降级
* `Catalog` —— builtin / user / project 三层加载，同名高优先级覆盖
* `fork_definition` —— 不走角色定义时的 Fork 式临时定义

本包只依赖 permission 与标准库：真正构造 Agent 的逻辑在 `codepulse.agent`，
避免 agent ↔ subagent 互相引用。
"""

from .catalog import AGENTS_DIR, Catalog, confirm_pending, load_catalog, load_catalog_with_pending
from .definition import FORK_NAME, Definition, Source, VALID_ISOLATION, VALID_MODELS
from .embed import builtin_definitions, fork_definition
from .parser import AGENT_NAME_PATTERN, parse_definition, parse_file, split_frontmatter_and_body

__all__ = [
    "AGENTS_DIR",
    "AGENT_NAME_PATTERN",
    "Catalog",
    "Definition",
    "FORK_NAME",
    "Source",
    "VALID_ISOLATION",
    "VALID_MODELS",
    "builtin_definitions",
    "confirm_pending",
    "fork_definition",
    "load_catalog",
    "load_catalog_with_pending",
    "parse_definition",
    "parse_file",
    "split_frontmatter_and_body",
]
