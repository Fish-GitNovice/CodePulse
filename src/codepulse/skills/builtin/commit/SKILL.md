---
name: commit
description: 分析 git diff 并生成规范的 commit
allowed_tools: [bash, read_file, grep]
mode: inline
---

# 任务

帮助用户把当前工作区的变更整理成一个规范的 git commit。

## 步骤

1. 运行 `git status` 查看当前变更概览。
2. 运行 `git diff` 与 `git diff --staged`，分别查看未暂存与已暂存的具体变更。
3. 分析变更内容，确定提交类型与范围：
   - feat: 新功能
   - fix: 缺陷修复
   - docs: 文档变更
   - refactor: 重构
   - test: 测试
   - chore: 构建或工具变更
4. 生成 commit message，格式为 `type(scope): description`。
5. 逐个文件执行 `git add <文件>`；不要使用 `git add -A`，避开 `.env`、密钥、临时脚本等不该入库的文件。
6. 执行 `git commit -m "<message>"` 完成提交。
7. 如果用户通过参数补充了说明，把说明纳入 commit message。

## 注意事项

- description 用英文书写，不超过 72 个字符。
- 变更跨越多个不相关主题时，先建议用户拆分成多个 commit，不要一次性全部提交。
- 对某个变更的用途有疑问时，先向用户确认，不要靠猜测决定是否提交。

$ARGUMENTS
