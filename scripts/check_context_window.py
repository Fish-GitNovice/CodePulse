"""打印某个工作区**真正生效**的模型清单、上下文窗口与压缩阈值。

为什么需要它：桌面端读的是「工作区配置」——``<工作区>/.codepulse/config.yaml``，
没有才继承 ``~/.codepulse/config.yaml``。改错文件时值不会变，而 CLI 里随手
``load()`` 那个目录又恰好是对的，于是「改了却没生效」很难看出来。这个脚本
走的是和界面同一条解析链（``model_scope``），一次把「哪份文件 + 每个模型
解析出多少」都摊开。

用法::

    python scripts/check_context_window.py                    # 当前目录
    python scripts/check_context_window.py <工作区路径>
    python scripts/check_context_window.py <路径> --expect 300000   # 不一致时退 1

只读，不写盘、不联网、不需要 Qt。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from codepulse.compact.budget import compaction_threshold, input_limit  # noqa: E402
from codepulse.config import ConfigError, load  # noqa: E402
from codepulse.llm.validator import resolve_context_window  # noqa: E402
from codepulse.model_scope import WORKSPACE, catalogue_path, describe  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="查看工作区生效的上下文窗口")
    parser.add_argument("project", nargs="?", default=".", help="工作区路径，默认当前目录")
    parser.add_argument("--expect", type=int, default=0,
                        help="期望的窗口值；任一模型不一致时退出码为 1")
    args = parser.parse_args(argv)

    project = Path(args.project).resolve()
    path = catalogue_path(project, WORKSPACE)
    if path is None:
        print(f"工作区 {project} 没有可用的模型配置（既没有工作区配置，也没有全局配置）")
        return 2
    try:
        config = load(path, project_root=project if path.parent.parent == project else None)
    except ConfigError as exc:
        print(f"配置无法加载：{exc}")
        return 2

    title, subtitle = describe(path, project)
    print(f"工作区      : {project}")
    print(f"生效配置    : {path}")
    print(f"清单来源    : {title}（{subtitle}）")
    print()
    header = f"{'模型':30s} {'显式值':>10s} {'生效窗口':>10s} {'压缩阈值':>10s} {'输入上限':>10s}"
    print(header)
    print("-" * len(header))
    mismatched = []
    for cfg in config.providers:
        window = resolve_context_window(cfg.context_window, cfg.model, cfg.protocol)
        output = int(cfg.max_output_tokens or 0)
        explicit = "-" if cfg.context_window is None else f"{cfg.context_window:,}"
        print(f"{cfg.model:30s} {explicit:>10s} {window:>10,} "
              f"{compaction_threshold(window):>10,} {input_limit(window, output):>10,}")
        if args.expect and window != args.expect:
            mismatched.append(cfg.model)

    if mismatched:
        print(f"\n与期望的 {args.expect:,} 不一致：{', '.join(mismatched)}")
        return 1
    if args.expect:
        print(f"\n全部模型窗口均为 {args.expect:,}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
