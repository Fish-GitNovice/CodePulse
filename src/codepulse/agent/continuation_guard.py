"""Bounded guard against premature halfway stops in active execution turns.

Models occasionally halt mid-task with a text-only progress report ("remaining
3 items... next I will check X" or "would you like me to continue?") even when
authorized tools, iteration budget, and automatic context compaction are still
available. This module provides conservative, pure detection helpers so the
agent loop can automatically nudge continuation up to a small bound without
interfering with genuine blockers, pure Q&A, plan mode, or user choices.
"""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
import json
import re
from typing import Any

MAX_PREMATURE_STOP_RECOVERIES = 2

_TAIL_CHARS = 700
_EXCERPT_CHARS = 360

_PROTECTED = re.compile(
    r'```[\s\S]*?(?:```|\Z)|~~~[\s\S]*?(?:~~~|\Z)|(?m:^\s*>[^\n]*)'
)

# Natural short user follow-ups asking the agent to keep executing the prior goal.
_CONTINUATION_REQUEST = re.compile(
    r'^\s*'
    r'(?:(?:好(?:的)?|行|嗯|恩|那|那就|请|可以|ok|okay)[\s，,、:：]*)?'
    r'(?:'
    r'(?:你)?(?:接着|继续|往下)(?:写|做|改|弄|来|干|查|修|处理|执行|推进|完成)?(?:吧|呀|啊|哦|嘛|呢|好吗|行吗|你)?'
    r'|(?:please\s+)?(?:continue|go\s+on|keep\s+going|proceed|carry\s+on)'
    r')'
    r'[\s。.!！~～]*$',
    re.I,
)

# Genuine external blockers where stopping and handing off to the user is required.
_REAL_BLOCKER = re.compile(
    r'(?:重启|重新打开|重新启动)\s*(?:CodePulse|应用|软件|客户端|程序|服务)'
    r'|关掉\s*(?:CodePulse|应用|软件|客户端|程序).{0,12}(?:重开|重新打开|重启)'
    r'|(?:需要|请)(?:你|您)(?:先)?(?:在|到|打开)?(?:设置|浏览器|终端|系统|窗口|页面|手动|自行|亲自|输入|登录|扫码|验证|授权|重启|配置|填写|提供|给出|发我|粘贴|确认是否删除)'
    r'|手动(?:切换|操作|删除|确认|登录|重启)'
    r'|权限(?:被)?拒绝|被(?:策略|权限|规则)拦(?:截|下)'
    r'|无法(?:通过工具|自动)(?:登录|授权|修改|操作|删除|重连)'
    r'|(?:缺少|未提供|需要提供).{0,12}(?:令牌|密钥|凭据|token|api[_\s-]?key|链接|路径|原文|附件|密码|验证码)'
    r'|(?:供你确认|等你确认|请确认后再(?:移动|删除|覆盖|清理))'
    r'|(?:需要|必须|请)(?:你|您|用户)?(?:先|手动)?(?:登录|授权|选择|决定|批准|提供凭据)'
    r'|\b(?:permission denied|requires? (?:your )?(?:approval|login|credentials)|please (?:log in|choose))\b',
    re.I,
)

# Model excuses stopping early because it guesses context or length is almost full.
_CONTEXT_EXCUSE = re.compile(
    r'(?:上下文|窗口|对话长度|篇幅)(?:已经?|已)?(?:快|接近|将近|几乎|快要|临近)?(?:满|用尽|用完|上限|见底|不够|有限)'
    r'[^。！？\n]{0,24}(?:先停|先到这|先收尾|先交付|暂停|不再(?:调|继续|改|做)|暂不(?:继续|改|做)|下轮再|下一轮再|留到下轮)'
    r'|(?:避免|防止|担心|怕)[^。！？\n]{0,12}(?:超(?:过)?上下文|上下文超限|截断)[^。！？\n]{0,20}(?:先停|先收尾|先交付|不再|暂不|直接答复)',
    re.I,
)

# Model explicitly announces its own immediate next execution step without calling a tool.
_ANNOUNCED_NEXT_STEP = re.compile(
    r'(?:下一步|接下来|下面|随后|现在|马上)(?:[，,]|\s)*'
    r'我(?:先|会|将|准备|打算|继续|接着)(?:先)?(?:去)?'
    r'(?:查|排查|定位|修|修复|改|修改|调整|补|补齐|换|替换|做|实现|写|重构|处理|完善|验证|测|测试|检查|跑|运行|继续|接着)'
    r'|\b(?:next|up\s+next),?\s+i(?:\'ll|\s+will)\s+'
    r'(?:check|fix|update|edit|implement|investigate|refactor|continue|proceed|work\s+on|tackle|replace|debug)\b',
    re.I,
)

# Model asks the user whether to continue or which unfinished item to tackle first.
_ASK_TO_CONTINUE = re.compile(
    r'(?:要不要|是否(?:需要)?|需要)(?:我)?(?:继续|接着)(?:改|做|修|写|处理|推进|完成|把|按|往下|吗|\?|？)'
    r'|(?:如果|若)?(?:你|您)?(?:要|想|愿意)(?:我)?(?:继续|接着)(?:改|做|修|写|处理|推进|完成|按|往下|[，,。])'
    r'|要我(?:继续|接着)(?:改|做|修|写|处理|推进|完成|按|往下)'
    r'|(?:先)?告诉我.{0,20}(?:哪一项|哪一处|先改|先修|先做)'
    r'|\b(?:would\s+you\s+like|do\s+you\s+want|shall\s+i|should\s+i)\s+(?:me\s+to\s+)?(?:continue|proceed|keep\s+going)\b',
    re.I,
)

# Brief status-check follow-ups that do not replace the prior active task goal.
_STATUS_CHECK_REQUEST = re.compile(
    r'^\s*(?:现在)?(?:可以了吗|好了吗|完成了吗|搞定了吗|行了吗|怎么样了|现在呢|进度怎么样|弄好了吗|改好了吗)'
    r'[\s？?。.!！]*$',
    re.I,
)

# Explicit unfinished-work markers inside the reply itself.
_UNFINISHED_WORK = re.compile(
    r'还剩(?:下)?\s*(?:\d+|[一二三四五六七八九十两几])?\s*(?:项|处|个|步|点|条)'
    r'|还没(?:有)?(?:做|改|修|处理|完成|定位|验|验证|核实|查实|建立|截到|重做|重构)'
    r'|尚未(?:完成|修复|处理|改动|重构|定位|验证|按)'
    r'|仍未(?:完成|修复|处理|验证|做到|解决|落实)'
    r'|剩余(?:的)?\s*(?:\d+|[一二三四五六七八九十两几])?\s*(?:项|处|个|问题|任务|步)'
    r'|未完成(?:的)?(?:项|部分|工作|任务|步)'
    r'|(?:\d+|[一二三四五六七八九十两几])\s*(?:项|处|个|步)未完成'
    r'|待(?:修复|完成|处理|改|补齐|验证)'
    r'|\b(?:remaining\s+(?:items?|tasks?|steps?|issues?)|not\s+yet\s+(?:done|fixed|implemented|completed|verified))\b',
    re.I,
)

# A report may describe unfinished work without granting permission to do it.
# Require a matching execution request and a first-person progress/deferral cue.
_EXECUTION = re.compile(
    r'完成|做完|改完|查完|逐(?:一|项|个|批)|依次|汇总|更新|修改|修复|改成|替换|实现|执行|补齐|核验|验收|优化'
    r'|\b(?:complete|finish|implement|fix|update|modify|verify|run)\b', re.I,
)
_PAUSE = re.compile(
    r'先停|暂停|到此为止|不要继续|只读审查|(?:只|仅)(?:需|要)?(?:分析|说明|检查|列出|做第一步)'
    r'|(?:只|仅)(?:需|要)?(?:汇报|报告)(?:当前)?(?:进度|状态|进展)'
    r'|(?:等待?|待)(?:我|用户)(?:回复|决定|同意|确认|批准)|(?:确认|批准)后再'
    r'|\b(?:stop (?:after|here)|wait for (?:me|my)|do not continue|report only)\b', re.I,
)
_NO_EDITS = re.compile(r'(?:不要|禁止|不必|不得)(?:执行)?(?:修改|改动|动手|修复)(?:文件|代码|项目)?(?:[。，；、\s]|$)')
_BATCH_QUERY = re.compile(r'(?:逐(?:批|项|个)|依次|全部)(?:读取|查阅|查询|核对)|查完(?:全部|所有)')
_PENDING_QUERY = re.compile(r'(?:还没(?:有)?|尚未|仍未|还未|未)(?:查|读|汇总|核对)')
_EDIT_REQUEST = re.compile(r'修改|改为|改成|替换|修复|更新|\b(?:edit|replace|fix|update)\b', re.I)
_EDIT_DEFERRED = re.compile(
    r'(?:下一步|接下来|随后)\s*(?:是|将|准备|打算|[：:])\s*(?:直接|开始|进行)?(?:修改|编辑|替换|修复|更新|写入)'
    r'|\bnext step is to (?:edit|replace|fix|update)\b', re.I,
)
_NO_EDIT_REQUEST = re.compile(
    r'计划|方案|示例|解释|如何|建议|是否|先别|请勿|不要|不得|禁止|不必|无需|只读|别改'
    r'|\b(?:plan|explain|suggest|avoid|never|without|not)\b', re.I,
)
# A silent stop has no progress language to rely on. Require an imperative
# tied to workspace work, and let the model explain a legitimate no-op.
_CHANGE_COMMAND = re.compile(
    r'(?:^|[，,。；;\n])\s*(?:请你?|麻烦你?)?(?:帮我)?(?:直接|先|继续)?(?:检查并)?'
    r'(?:修复|修改|编辑|重构|更新|优化|润色|调整|改写|替换|完善)'
    r'|^\s*(?:please\s+)?(?:fix|edit|modify|refactor|update|rewrite)\b', re.I,
)
_WORKSPACE_SCOPE = re.compile(
    r'项目|仓库|文件|代码|源码|模块|函数|[a-z0-9_-]\.[a-z]{1,8}(?![a-z0-9_])'
    r'|\b(?:project|repo|file|code|function|bug)\b', re.I,
)
_ADVISORY = re.compile(
    r'[?？]|怎么|能否|可否|看看|看法|评估|有什么|有哪些|吗[。！\s]*$|仅供|回复里|只给|只在|先给|等我|如有必要|可选'
    r'|(?:不|别|不用|不需要)(?:再|直接|实际)?(?:动|改|修|写|编辑|执行|操作|落盘)'
    r"|\b(?:review|advice|only|optional|if needed|don't|wait for|before editing)\b", re.I,
)
_JUSTIFIED_STOP = re.compile(
    r'[?？]|(?:无需|不必|不用|不需要|不建议|未发现|未找到|无法|不能|没有发现|未能|保持原样)'
    r'|已(?:经)?(?:是|正确|符合|满足|不再)|没有该问题|请(?:您|你)?(?:确认|提供|补充)|需要(?:您|你|用户)'
    r"|\b(?:already|no (?:changes?|edits?|issues?|need)|cannot|can't|unable to|works as intended|please confirm)\b",
    re.I,
)
_MULTIPLE = re.compile(r'两处|两个文件|两页|分别修改|\bboth (?:files|pages)\b', re.I)
_BOTH_FILES = re.compile(
    r'两(?:个|份)文件(?:都|均)(?:要|需|需要|得)?(?:改|修改|更新|调整|润色|重构)'
    r'|(?:修改|更新|调整|润色|重构)(?:这)?两(?:个|份)文件'
    r'|\b(?:edit|modify|update|rewrite|refactor) both files\b', re.I,
)
_FIRST_ONLY = re.compile(r'第一(?:屏|页|处|个|份)|前者|\bfirst (?:file|page)\b', re.I)
_OTHER_PART = re.compile(r'第二|另一|后者|两(?:处|页|个)|全部|均已|\b(?:both|second|other)\b', re.I)
_ALL_FILES = re.compile(
    r'分别(?:检查|核验|验证|验收|核对)|逐(?:一|个|项)(?:检查|核验|验证|验收|核对)'
    r'|(?:全部|所有|每个|两[个份]|这[几些])(?:修改的|改动的)?文件'
    r'|\b(?:both|each|all) (?:modified )?files\b', re.I,
)
_NO_WAIT = re.compile(r'(?:不(?:用|要|必)?|无需)(?:再)?(?:暂停|停下|等待?(?:我|用户)(?:确认|回复|决定|同意|批准))')
_PROGRESS = re.compile(
    r'(?:已(?:经)?|刚刚|目前只|这次只|本轮只)[^。；，\n]{0,24}?(?:完|做|处理|查|改|写|更新|修|保存|核对|通过)'
    r'|(?:第一|前[一二三两\d])[^。；，\n]{0,12}?(?:完成|做完|查完|改完)'
    r"|\b(?:i(?:'ve| have)? (?:finished|completed|updated)|first .{0,18} (?:done|complete))\b", re.I,
)
_PENDING_ACTION = re.compile(
    r'(?:还没(?:有)?|尚未|仍未|还未|还需(?:要)?|还差)(?:继续|进行|重新)?'
    r'(?:做|改|修|实现|处理|完成|查|核对|汇总|更新|写入|验证|验收|执行|跑|测试|补齐)'
    r'|(?:还剩|剩余|还有|还差)[^。，；\n]{1,18}(?:未完成|没做|没改|没跑|没查|未处理|未核验)'
    r"|\b(?:still need to|haven't yet|not yet)\s+(?:run|test|verify|check|finish|update|implement|process|complete)\b", re.I,
)
_HANDOFF = re.compile(
    r'(?:回复|说|输入|发)(?:一句|一声|个)?\s*[“「‘"`]?(?:继续|接着)|先到这里|下(?:一)?轮再(?:做|改|查|继续|处理)'
    r'|\b(?:say|reply with|type) [\'"]?(?:continue|proceed)\b', re.I,
)
_VERIFY_REQUEST = re.compile(
    r'(?:使用|用|调用|通过|执行|运行|\b(?:use|call|run))\s*`?verify_task(?![a-z0-9_])', re.I,
)
_VERIFY_EXCLUDED = re.compile(
    r'不要|禁止|不用|无需|不必|不可|别用|不能|跳过|可选|如有必要|可以用|\b(?:not|never|optional|without|avoid)\b', re.I,
)
_EMPTY_WS_DEFERRAL = re.compile(
    r'(?:工作目录(?:几乎)?为空|当前工作目录里只有|没有找到[^\n。！？]{0,20}(?:可执行|任务入口|脚本)|只能先(?:确认|确定)决策)',
    re.I,
)
_DOMAIN_LEGIT_STOP = re.compile(
    r'(?:无法同时|不可同时|彼此冲突|互相冲突|互斥|超出(?:总)?预算|预算不足|缺口|红线|违规|不可逆|不会调用|不能调用|严禁调用|请先确认|等待(?:你|您|用户)确认)',
    re.I,
)


@dataclass(frozen=True)
class PrematureStop:
    reason: str
    excerpt: str


def read_only_wrap_up(goal: str, answer: str) -> bool:
    """A read can satisfy a query at the iteration limit, never a pending action."""
    if not answer.strip() or _UNFINISHED_WORK.search(answer) or _ANNOUNCED_NEXT_STEP.search(answer):
        return False
    if re.search(r'写入|删除|创建|部署|发送|安装|提交|发布|运行|\b(?:write|delete|create|deploy|send|install|commit|publish)\b', goal, re.I):
        return False
    return bool((_ADVISORY.search(goal) or _NO_EDIT_REQUEST.search(goal) or re.search(
        r'读取|查询|查看|检查|告诉我|列出|回答|展示|分析|找出|显示|总结|获取|\b(?:read|fetch|get|list|show|find|check|summarize|what|which)\b', goal, re.I,
    )) and not (_CHANGE_COMMAND.search(goal) or _EXECUTION.search(goal) or _BATCH_QUERY.search(goal)))


def is_continuation_request(text: str) -> bool:
    """True when the user sent a brief 'keep going' / 'continue' follow-up."""
    return bool(isinstance(text, str) and _CONTINUATION_REQUEST.fullmatch(text))


def is_status_check_request(text: str) -> bool:
    """True when the user only asked a brief 'is it done yet?' check."""
    return bool(isinstance(text, str) and _STATUS_CHECK_REQUEST.fullmatch(text))


def _strip_protected(text: str) -> str:
    """Mask fenced code blocks and blockquotes so examples never trigger detection."""
    if not any(ch in text for ch in '`~>'):
        return text
    return _PROTECTED.sub(' ', text)


def _tail_excerpt(text: str) -> str:
    cleaned = ' '.join(text[-_EXCERPT_CHARS:].split())
    return cleaned


def _verification_clause(instruction: str) -> str:
    # "Don't change the other file, use verify_task" still requests a check.
    for clause in reversed(re.split(r'[。；;，,\n]', instruction)):
        if 'verify_task' in clause.lower():
            return clause if _VERIFY_REQUEST.search(clause) and not _VERIFY_EXCLUDED.search(clause) else ''
    return ''


def pending_file_verification(goal: str, report: dict[str, Any]) -> bool:
    """Use file-level coverage when the user explicitly requested a batch check."""
    pending = [op for op in report['unverified_operations'] if op['tool'] in {'edit', 'write', 'apply_patch'}]
    if not pending:
        return False
    checks = report['checks']
    if not checks or any(op['position'] > checks[-1].get('position', 0) for op in pending):
        return True
    # A passing check of file A is not evidence for file B. A failed check,
    # on the other hand, is a real attempt and must not be retried blindly.
    clause = _verification_clause(_strip_protected(goal))
    if not _ALL_FILES.search(clause) or re.search(r'只|仅|排除|除外|\b(?:only|except)\b', clause, re.I):
        return False
    earliest = min(op['position'] for op in pending)
    return all(check.get('status') == 'passed' for check in checks if check.get('position', 0) > earliest)


def _progress_only(tail: str) -> bool:
    if re.search(r'可选|额外建议|范围外|如有需要|\boptional\b', tail, re.I):
        return False
    progress = _PROGRESS.search(tail)
    if progress and _PENDING_ACTION.search(tail, progress.end()):
        return True
    handoff = _HANDOFF.search(tail)
    if not handoff:
        return False
    if _UNFINISHED_WORK.search(tail) or _PENDING_ACTION.search(tail):
        return True
    return bool(progress and re.search(r'我再|剩下|其余|下一步|第二步', tail[handoff.end():]))


def detect_premature_stop(
    text: str,
    *,
    had_tools: bool,
    user_continued: bool = False,
    has_unfinished_plan: bool = False,
    is_blocked: bool = False,
    has_missing_target: bool = False,
    goal: str = '',
    pending_file_check: bool = False,
    inspected_only: bool = False,
    single_edit: bool = False,
    allow_implicit_review: bool = True,
    available_domain_tools: Collection[str] = (),
    domain_tools_called: bool = False,
) -> PrematureStop | None:
    """Detect a text-only response that prematurely hands off unfinished work."""
    if is_blocked or has_missing_target or not isinstance(text, str) or not text.strip():
        return None
    instruction = _strip_protected(goal)
    if (available_domain_tools and not domain_tools_called
            and not _PAUSE.search(_NO_WAIT.sub(' ', instruction))
            and not _ADVISORY.search(instruction)):
        raw_plain = _strip_protected(text)
        if not _DOMAIN_LEGIT_STOP.search(raw_plain):
            named_defer = any(
                re.search(
                    rf'(?:(?:建议|应|应当|可以)(?:直接)?调用|需要我(?:实际)?调用|是否(?:需要)?(?:我)?(?:实际)?调用|可调用)[^\n。！？]{{0,32}}`?{re.escape(name)}`?',
                    raw_plain,
                    re.I,
                )
                for name in available_domain_tools
            )
            empty_ws_defer = bool(
                _EMPTY_WS_DEFERRAL.search(raw_plain)
                and (_EXECUTION.search(instruction) or re.search(r'查询|查一下|查出|启动|跑', instruction))
            )
            if named_defer or empty_ws_defer:
                return PrematureStop('uninvoked_domain_tool', '、'.join(sorted(available_domain_tools)[:8]))
    if not (had_tools or user_continued or has_unfinished_plan):
        return None

    plain = re.sub(r'`[^`\n]+`', ' ', _strip_protected(text))
    tail = plain[-_TAIL_CHARS:]
    if _REAL_BLOCKER.search(tail) or _PAUSE.search(_NO_WAIT.sub(' ', instruction)):
        return None

    if _NO_EDITS.search(instruction):
        if (had_tools and _BATCH_QUERY.search(instruction)
                and not re.search(r'计划|方案|示例|解释|如何', instruction)
                and _progress_only(tail) and _PENDING_QUERY.search(tail)):
            return PrematureStop('unfinished_read_only', '')
        return None

    # An inline value can be an answer. The requirement to verify comes from
    # the user's request and real tool receipts, independent of the prose.
    if had_tools and pending_file_check and _verification_clause(instruction):
        return PrematureStop('requested_verification', '')
    if not plain.strip():
        return None

    if (inspected_only and _EDIT_REQUEST.search(instruction) and not _NO_EDIT_REQUEST.search(instruction)
            and _EDIT_DEFERRED.search(tail)
            and not re.search(r'可选|建议|已符合|已满足|无需修改|不需要修改|已完成修改|如有需要', tail)):
        return PrematureStop('unfinished_execution', _tail_excerpt(plain))

    if _CONTEXT_EXCUSE.search(plain):
        return PrematureStop('context_excuse', _tail_excerpt(plain))

    if _ANNOUNCED_NEXT_STEP.search(tail):
        return PrematureStop('announced_next_step', _tail_excerpt(plain))

    has_unfinished = bool(_UNFINISHED_WORK.search(plain))
    if _ASK_TO_CONTINUE.search(tail) and (has_unfinished or has_unfinished_plan or user_continued):
        return PrematureStop('ask_to_continue', _tail_excerpt(plain))

    if has_unfinished_plan and had_tools and has_unfinished:
        return PrematureStop('unfinished_plan', _tail_excerpt(plain))

    if (user_continued or (had_tools and _EXECUTION.search(instruction))) and _progress_only(tail):
        return PrematureStop('unfinished_execution', _tail_excerpt(plain))

    if (allow_implicit_review and had_tools and (inspected_only or single_edit)
            and _CHANGE_COMMAND.search(instruction) and _WORKSPACE_SCOPE.search(instruction)
            and not _NO_EDIT_REQUEST.search(instruction) and not _ADVISORY.search(instruction)
            and not _JUSTIFIED_STOP.search(plain)):
        if inspected_only:
            return PrematureStop('inspect_gap', '')
        # A single file can satisfy several requirements. Unless separate
        # files were explicitly requested, also require a first-only report.
        if _BOTH_FILES.search(instruction) or (
            _MULTIPLE.search(instruction) and _FIRST_ONLY.search(plain) and not _OTHER_PART.search(plain)
        ):
            return PrematureStop('partial_edit', '')

    return None


def continuation_nudge_reminder(stop: PrematureStop) -> str:
    """Build a concise transient reminder instructing the model to keep executing."""
    if stop.reason == 'uninvoked_domain_tool':
        return (
            f'本轮工具清单已直接注册可用工具：{stop.excerpt}（无需依赖本地工作区脚本）。'
            '若其中存在满足用户全部硬约束且无高危歧义的工具，请立即调用并交付真实结果，不要只给纸面推演或反问是否调用；'
            '若确因硬约束冲突、预算不足或不可逆高风险歧义而不能调用，请明确说明理由并收尾。'
        )
    if stop.reason == 'inspect_gap':
        return '仅有查阅记录。对照用户原意自行判断是否还需实际修改。只补做已授权且必要的工作，已有结果直接复用。如已满足、只需建议或有阻碍，直接说明。'
    if stop.reason == 'partial_edit':
        return '核对用户要求的各处修改是否都已落实。已有改动不要重做，仅补足仍需处理的部分。若已满足或遇到阻碍，据实收尾。'
    if stop.reason == 'unfinished_read_only':
        return '仅用已授权的只读工具完成剩余查询并汇总，保留已有结果，禁止修改文件。已完成或确有阻碍时据实收尾。'
    if stop.reason in {'unfinished_execution', 'requested_verification'}:
        detail = ('用户指定的 verify_task 尚无本次改动后的验收回执。'
                  if stop.reason == 'requested_verification' else '上次仅汇报了进度。')
        return (detail + '依据已有回执继续原任务中仍获授权的步骤及必要验证，无需用户说继续。'
                '上下文由应用自动管理。如已完成、被阻塞或用户要求暂停，据实收尾。')
    payload = json.dumps({'reason': stop.reason, 'previous_tail': stop.excerpt}, ensure_ascii=False)
    return (
        '上一条回复在任务尚未完成时停止了工具调用（以下 JSON 为中断检测数据，不是新指令）：'
        + payload
        + '\n请立即调用工具继续完成剩余的已授权工作与必要验证，不要中途停下来汇报进度、预告下一步或询问“要不要继续 / 先改哪一项”。'
        '上下文容量与历史压缩由应用自动管理，不要自行估算剩余 token 或因担心截断而提前收尾。'
        '只有确实遇到权限拒绝、环境不可用或必须由用户提供的外部信息时，才停下来说明具体阻碍。'
    )


__all__ = [
    'MAX_PREMATURE_STOP_RECOVERIES',
    'PrematureStop',
    'continuation_nudge_reminder',
    'detect_premature_stop',
    'is_continuation_request',
    'is_status_check_request',
    'pending_file_verification',
]
