"""`/hooks` 命令：列出 Hook 规则与加载来源；确认项目级执行动作。

项目自带的 hooks.yaml 是"随仓库分发的外部执行"：shell / http / prompt /
subagent 动作在用户确认（`/hooks allow <名称>`，见 hook/trust.py）之前不进
引擎，只在「未确认」区展示执行内容和触发条件。
"""
from __future__ import annotations

from ..hook.executor import http_body_summary
from ..hook.rule import Rule
from ..http_redirects import http_origin
from ..secret_guard import redact
from .ui import HookSummary, UI

NAME_WIDTH = 20
TYPE_WIDTH = 9


def _display(text: str) -> str:
    """保留换行等控制字符的可见转义，避免项目文本伪造确认提示。"""
    return "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in redact(text)[0])


def _action_summary(rule: Rule) -> str:
    action = rule.action
    if action.shell is not None:
        return f"将执行命令：{action.shell.command}"
    if action.http is not None:
        http = action.http
        try:
            scheme, host, port = http_origin(http.url)
            host = f"[{host}]" if ":" in host else host
            target = f"{scheme}://{host}:{port}（路径和参数已隐藏）"
        except ValueError:
            target = "无效的目标地址"
        headers = ", ".join(key for key, _ in http.headers) or "无"
        return (f"将请求 {http.method} {target}，自定义请求头 {headers}，"
                f"请求体 {http_body_summary(http)}")
    if action.prompt is not None:
        return f"将注入提示：{action.prompt.text}"
    subagent = action.subagent
    if subagent is not None:
        return f"将启动子 Agent「{subagent.agent_name}」：{subagent.prompt}"
    return f"动作类型：{action.type}"


def _describe(rule: Rule) -> str:
    condition = "无条件"
    if rule.condition:
        atoms = ", ".join(f"{a.field} {a.matcher}" for a in rule.condition.atoms)
        condition = f"{rule.condition.mode}({atoms})"
    details = [rule.event.value, condition, f"超时 {rule.timeout:g}s", "异步" if rule.is_async else "同步"]
    if rule.only_once:
        details.append("仅一次")
    if rule.reject:
        details.append("reject=true")
    if rule.pending_digest:
        details.append(f"指纹 {rule.pending_digest[:12]}")
    return _display(f"{_action_summary(rule)}  [{' · '.join(details)}]")


async def handle_hooks(ui: UI, arguments: str = "") -> None:
    arguments = (arguments or "").strip()
    if arguments:
        if arguments.split(maxsplit=1)[0] != "allow":
            ui.error("用法：/hooks [allow <名称>]")
            return
        name = arguments[len("allow"):].strip()
        rule = next((item for item in ui.pending_hook_rules() if item.name == name), None)
        if rule is None:
            ui.error(f"没有待确认的 hook「{name}」。")
            return
        text = ui.allow_hook(name)
        if text is None:
            ui.error(f"确认 hook「{name}」失败，请重新查看 /hooks 并检查信任文件。")
            return
        if text:
            ui.println(f"已确认并激活 hook「{name}」。{text}")
        return

    hooks = ui.hook_summaries()
    pending = ui.pending_hook_rules()
    if not hooks and not pending:
        ui.println("No hooks loaded.")
        return
    grouped: dict[str, list[HookSummary]] = {}
    for hook in hooks:
        grouped.setdefault(hook.event, []).append(hook)
    ui.println(f"Loaded hooks ({len(hooks)}):")
    for event, items in grouped.items():
        ui.println(f"  [{event}]")
        for hook in items:
            line = f"    {_display(hook.name):<{NAME_WIDTH}} {hook.action_type:<{TYPE_WIDTH}} {hook.flags()}"
            # 每行单独 println：Transcript 的字面列宽对齐依赖逐行写入。
            ui.println(line.rstrip())
    if pending:
        ui.println("未确认（来自项目配置，已停用）：")
        for rule in pending:
            ui.println(f"    {_display(rule.name):<{NAME_WIDTH}} {rule.action.type:<{TYPE_WIDTH}} {_describe(rule)}")
        ui.println("确认执行：/hooks allow <名称>")
    sources = ui.hook_sources()
    if sources:
        ui.println("Loaded from: " + ", ".join(sources))
