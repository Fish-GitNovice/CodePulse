"""Review and approve repository policy snapshots from explicit user commands."""
from .rule import RuleSet
from .task_trust import is_tasks_trusted, revoke_tasks, task_fingerprint, trust_tasks


def pending_scopes(rules: RuleSet) -> list[str]:
    """项目/本地文件里尚未确认的扩权配置范围。"""
    return [policy.scope for policy in rules.policies if policy.pending]


def pending_notice(rules: RuleSet) -> str:
    """给启动提示用的一句话；没有待确认配置时返回空串。"""
    scopes = pending_scopes(rules)
    if not scopes:
        return ""
    labels = {"project": "项目", "local": "本地"}
    names = "、".join(labels.get(scope, scope) for scope in scopes)
    return (f"{names}权限配置尚未确认：放行规则和额外目录暂未生效，拒绝规则仍然有效。"
            "输入 /permission policies 查看，确认后才会生效。")


def policy_command(rules: RuleSet, arguments: str) -> str:
    parts = arguments.split()
    if parts == ["policies"]:
        rules.reload()
        lines = ["项目权限配置：拒绝规则始终有效，放行规则和额外目录需确认；命令获准后使用当前系统账号运行。"]
        for policy in rules.policies:
            state = "待确认" if policy.pending else "已确认" if policy.trusted else "无待确认的扩权配置"
            lines += [f"\n{policy.scope} · {state} · {policy.path}", policy.summary or "无扩权配置"]
            if policy.pending:
                lines.append(f"确认当前版本：/permission trust {policy.scope} {policy.fingerprint}")
            lines.append(f"撤销此文件的授权：/permission revoke {policy.scope}")
        if not rules.policies:
            lines.append("当前项目没有权限配置文件。")
        task_fp = task_fingerprint(rules.cwd)
        task_state = "已信任" if is_tasks_trusted(rules.cwd, rules.user_dir) else "未信任"
        lines.append(f"\ntasks · {task_state} · acceptEdits 自动项目任务（pytest/npm/pnpm/yarn/ruff）")
        if task_state == "未信任":
            lines.append(f"确认当前执行配置：/permission trust-tasks {task_fp}")
        lines.append("撤销项目任务信任：/permission revoke-tasks")
        if rules.broad_grants:
            lines.append("\n宽授权规则（放行任意参数，建议逐步收敛为按参数授权）：")
            for rule in rules.broad_grants:
                lines.append(f"- {rule.source.name}: {rule.tool}({rule.pattern})（宽规则：任意参数）")
        return "\n".join(lines)
    if len(parts) == 3 and parts[0] == "trust" and parts[1] in {"project", "local"}:
        rules.trust_config(parts[1], parts[2])
        return "已确认该版本的项目权限配置；内容变更后需重新确认。"
    if len(parts) == 2 and parts[0] == "revoke":
        rules.revoke_config(parts[1])
        return "已撤销该权限文件的放行授权；拒绝规则保留，当前权限模式保持不变。"
    if len(parts) == 2 and parts[0] == "trust-tasks":
        trust_tasks(rules.cwd, rules.user_dir, fingerprint=parts[1])
        return "已信任当前执行配置指纹，acceptEdits 模式下可自动运行项目任务；配置变更后需重新确认。"
    if parts == ["revoke-tasks"]:
        revoke_tasks(rules.cwd, rules.user_dir)
        return "已撤销本仓库的 acceptEdits 项目任务自动放行信任。"
    raise ValueError(
        "用法：/permission policies | trust <project|local> <配置指纹> | revoke <project|local>"
        " | trust-tasks <执行配置指纹> | revoke-tasks"
    )
