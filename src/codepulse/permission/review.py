"""Review and approve repository policy snapshots from explicit user commands."""
from .rule import RuleSet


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
        return "\n".join(lines)
    if len(parts) == 3 and parts[0] == "trust" and parts[1] in {"project", "local"}:
        rules.trust_config(parts[1], parts[2])
        return "已确认该版本的项目权限配置；内容变更后需重新确认。"
    if len(parts) == 2 and parts[0] == "revoke":
        rules.revoke_config(parts[1])
        return "已撤销该权限文件的放行授权；拒绝规则保留，当前权限模式保持不变。"
    raise ValueError("用法：/permission policies | trust <project|local> <配置指纹> | revoke <project|local>")
