"""Fixed budgets for context management."""

# Character budgets match read/bash/web output limits, including CJK text.
SINGLE_RESULT_CHARS = 64_000
MESSAGE_RESULT_CHARS = 160_000
SUMMARY_OUTPUT_RESERVE = 20_000
# 175K / 200K defines the proportional trigger for windows >= 200K (87.5%).
# Smaller windows retain conservative reserves; output budgets can trigger earlier.
AUTO_COMPACT_TOKEN_LIMIT = 175_000
AUTO_COMPACT_MIN_WINDOW = 200_000
AUTO_SAFETY_MARGIN = 13_000
MANUAL_SAFETY_MARGIN = 3_000
RECENT_TOKEN_MINIMUM = 10_000
RECENT_MESSAGE_MINIMUM = 5
RECENT_FILE_LIMIT = 5
FILE_SNAPSHOT_TOKEN_LIMIT = 1_200
AUTO_FAILURE_LIMIT = 3
SUMMARY_PTL_DIRECT_RETRIES = 3
PTL_DROP_RATIO = 0.2
# 摘要请求遇到限流 / 网络 / 上游 5xx 时的内部重试次数。摘要是全应用最大的一次
# 请求，也是中转站最容易 429 的一次；没有这层重试，三次抖动就够把熔断推上去、
# 停掉整个会话的自动压缩。
SUMMARY_MAX_RETRIES = 2
SUMMARY_RETRY_MAX_DELAY = 8.0
# One deadline covers streaming, transient retries and input reductions together.
SUMMARY_TIMEOUT = 60.0
SUMMARY_MAX_REDUCTIONS = 6
# 摘要输出预算的下限：小窗口模型按窗口 1/4 收窄后仍不低于这个值。
SUMMARY_MIN_OUTPUT = 1024
CHARS_PER_TOKEN = 3.5
PREVIEW_HEAD_CHARS = 4_096
PREVIEW_TAIL_CHARS = 1_024
PREVIEW_LINE_LIMIT = 160
# 摘要输入里单条工具数据（tool_use 参数 / tool_result）的字符截断线。
# 摘要要的是"做过什么、得到什么"，不是每个字节；完整原文在压缩归档里。
SUMMARY_TOOL_SNIPPET_CHARS = 2_000
