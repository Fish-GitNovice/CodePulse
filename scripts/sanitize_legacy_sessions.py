"""就地脱敏历史会话记录（2026-11-18 审计 H-1 的清理工具）。

secret_guard 于 2026-11-14 才接入工具输出，此前的会话 jsonl 里可能原样保存
着工具读到的凭据。本脚本把已知密钥登记进 secret_guard 后对会话文件逐行
redact，只有命中时才原子重写；幂等，可重复运行。

密钥来源：项目与用户级 config.yaml 的 providers/image/video 段（含 ${ENV}
展开）。config.yaml.bak-* 手工备份不经过程序的 ACL 与 Git 防护，也不该长期
存在——--prune-backups 会在确认备份里的 key 与主配置一致后删除备份。

用法：
    python scripts/sanitize_legacy_sessions.py            # 只报告
    python scripts/sanitize_legacy_sessions.py --apply    # 写回脱敏结果
    python scripts/sanitize_legacy_sessions.py --apply --prune-backups
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from codepulse.secret_guard import MIN_REGISTERED_LENGTH, redact, register_secret, reset_registered  # noqa: E402

ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
SESSION_FILES = ("conversation.jsonl", "metadata.json")


def expand(value: str) -> str:
    match = ENV_REF.fullmatch(value.strip())
    if match:
        return os.environ.get(match.group(1), "")
    return value.strip()


def collect_keys(*config_paths: Path) -> list[str]:
    """从配置文件收集真实密钥值；只用于登记掩码，绝不打印。"""
    keys: list[str] = []
    for path in config_paths:
        if not path.is_file():
            continue
        try:
            import yaml

            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        rows = [data.get("providers"), data.get("image_generation"), data.get("video_generation")]
        for section in rows:
            items = section if isinstance(section, list) else [section]
            for item in items:
                if not isinstance(item, dict):
                    continue
                for field in ("api_key", "auth_password"):
                    value = expand(str(item.get(field) or ""))
                    if len(value) >= MIN_REGISTERED_LENGTH:
                        keys.append(value)
                for header in (item.get("headers") or {}).values() if isinstance(item.get("headers"), dict) else ():
                    value = expand(str(header or ""))
                    if len(value) >= MIN_REGISTERED_LENGTH:
                        keys.append(value)
    return keys


def sanitize_file(path: Path, apply: bool) -> int:
    """逐行脱敏；返回总命中数，仅 apply 模式写回，文件无命中时不触碰。"""
    try:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, UnicodeError):
        return 0
    total = 0
    rewritten: list[str] = []
    for line in lines:
        masked, hits = redact(line)
        total += hits
        rewritten.append(masked)
    # 已是掩码的值（[redacted] 本身形态上仍是"非空白值"）可能被 URL 密码等
    # 规则再次命中但文本不变：rewritten == lines 时不算作命中、不写回。
    changed = rewritten != lines
    if apply and changed:
        temporary = path.with_suffix(path.suffix + ".sanitize-tmp")
        temporary.write_text("".join(rewritten), encoding="utf-8")
        temporary.replace(path)
    return total if changed else 0


def find_sessions(roots: list[Path]) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for directory in root.glob("*/"):
            for name in SESSION_FILES:
                candidate = directory / name
                if candidate.is_file():
                    files.append(candidate)
    return files


def prune_backups(config_dir: Path, main_keys: set[str], apply: bool) -> None:
    for backup in sorted(config_dir.glob("config.yaml.bak*")):
        keys = set(collect_keys(backup))
        if main_keys and keys <= main_keys:
            if apply:
                backup.unlink()
                print(f"  已删除备份（密钥与主配置一致，无信息损失）：{backup.name}")
            else:
                print(f"  可删除（--apply --prune-backups）：{backup.name}（密钥与主配置一致）")
        else:
            print(f"  保留待人工确认（密钥与主配置不一致）：{backup.name}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="写回脱敏结果（默认只报告）")
    parser.add_argument("--prune-backups", action="store_true", help="删除密钥与主配置一致的手工备份")
    parser.add_argument("--project", default=os.getcwd(), help="项目根目录（默认当前目录）")
    args = parser.parse_args()

    home = Path.home() / ".codepulse"
    project = Path(args.project)
    project_config = project / ".codepulse" / "config.yaml"
    user_config = home / "config.yaml"

    reset_registered()
    # 手工备份（config.yaml.bak*）里可能存着已轮换的旧 key：一并登记进掩码
    # 表，保证历史会话里的旧 key 也能被识别。备份文件本身的处置见 prune。
    config_dir = project_config.parent if project_config.is_file() else home
    key_sources = [project_config, user_config, *sorted(config_dir.glob("config.yaml.bak*")),
                   *sorted(home.glob("config.yaml.bak*"))]
    keys = collect_keys(*key_sources)
    for key in keys:
        register_secret(key)
    print(f"已登记 {len(keys)} 把本机密钥（来源：项目/用户 config.yaml 及手工备份）")

    roots = [home / "sessions", project / ".codepulse" / "sessions"]
    targets = find_sessions(roots)
    if not targets:
        print("没有找到会话记录文件。")
    touched = 0
    for path in targets:
        hits = sanitize_file(path, args.apply)
        if hits:
            touched += 1
            state = "已脱敏" if args.apply else "待脱敏（--apply 写回）"
            print(f"  {state}: {path}（{hits} 处命中）")
    print(f"扫描 {len(targets)} 个会话文件，命中 {touched} 个。" + ("" if args.apply else "本次未写回。"))

    if args.prune_backups:
        config_dir = project_config.parent if project_config.is_file() else home
        print("检查手工备份：")
        prune_backups(config_dir, set(keys), args.apply)
        user_backups = sorted(home.glob("config.yaml.bak*"))
        if user_backups:
            prune_backups(home, set(keys), args.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
