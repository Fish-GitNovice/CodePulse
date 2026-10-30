# -*- coding: utf-8 -*-
"""按《WorkBuddy-工具失败标记-实现方案.md》给 codebuddy-lite-wb.mjs 打补丁。

修复一：命令结果构造补 error 字段（退出码≠0 且解释器不豁免时）
修复二：extractPersistedMcpUi 的 isError 判断补 exitCode 条件
修复三：errorResult 统一补 renderer，让错误有专门渲染
"""
import sys

PATH = r"D:\workbuddy\resources\app.asar.unpacked\cli\dist\codebuddy-lite-wb.mjs"

src = open(PATH, encoding="utf-8").read()
orig_len = len(src)
patches = []


def patch(name, old, new, expect=1):
    global src
    n = src.count(old)
    if n != expect:
        print(f"[FAIL] {name}: 匹配到 {n} 处（期望 {expect}）")
        sys.exit(1)
    src = src.replace(old, new)
    patches.append(name)
    print(f"[OK]   {name}")


# ---------- 新增 describeCommandFailure（模块级，插在 extractBaseCommand 之后） ----------
ANCHOR_TAIL = (
    'return s>=0&&(i=i.slice(s+1)),'
    'i.toLowerCase().endsWith(".exe")&&(i=i.slice(0,-4)),i||null}'
)
DESCRIBE = ANCHOR_TAIL + (
    'function describeCommandFailure(t,i){'
    'let{exitCode:n,signal:s,interruptReason:c,stderr:r,interpretation:a}=i;'
    'if("abort"===c)return null;'
    'if("timeout"===c)return"命令执行超时";'
    'if(s)return`命令被信号 ${s} 终止`;'
    'if(null===n||void 0===n||0===n)return null;'
    'if(a&&a.isError===!1)return null;'
    'if(a&&a.isError===!0&&a.message)return`命令退出码 ${n}：${a.message}`;'
    'let o=String(r||"").split("\\n").map(t=>t.trim()).find(t=>t.length>0)||"";'
    'return o?`命令退出码 ${n}：${o}`:`命令退出码 ${n}`}'
)
patch("插入 describeCommandFailure", ANCHOR_TAIL, DESCRIBE)

# ---------- 修复一 A：PowerShellTool.buildResult（文档引用的核心 buildResult） ----------
OLD_LET = (
    'P=null!==p?interpretCommandResult(t,p):null,I=[];return I.push(`Command: ${(0,pi.i5)(t)}`)'
)
NEW_LET = (
    'P=null!==p?interpretCommandResult(t,p):null,'
    'I=[],Q=describeCommandFailure({exitCode:p,signal:h,interruptReason:S,stderr:A,interpretation:P});'
    'return I.push(`Command: ${(0,pi.i5)(t)}`)'
)
patch("buildResult let 链加 Q", OLD_LET, NEW_LET)

OLD_RET = (
    '{content:I.join("\\n"),'
    'renderer:{type:"text",value:E.trimEnd()||`(completed in ${at.TimeUtils.formatDuration(R)})`},'
    'rawResponse:{exitCode:p,signal:h,interrupted:null!==S,'
    'safeDeleteEvents:i.safeDeleteEvents,'
    'stderrBytesTruncated:s.getTruncatedBytes(),stdoutBytesTruncated:n.getTruncatedBytes()}}'
)
NEW_RET = (
    '{content:I.join("\\n"),'
    'renderer:{type:"text",value:E.trimEnd()||`(completed in ${at.TimeUtils.formatDuration(R)})`},'
    '...(Q?{error:Q}:{}),'
    'rawResponse:{exitCode:p,signal:h,interrupted:null!==S,'
    'safeDeleteEvents:i.safeDeleteEvents,'
    'stderrBytesTruncated:s.getTruncatedBytes(),stdoutBytesTruncated:n.getTruncatedBytes()}}'
)
patch("buildResult 返回值加 error", OLD_RET, NEW_RET)

# ---------- 修复一 B：PowerShell 编排器（sandbox orchestrator）结果路径 ----------
OLD_ORCH = (
    'U&&B.push(U),{content:B.length>0?B.join("\\n\\n"):`Command completed with exit code ${L}`,'
    'rawResponse:{exitCode:L,signal:S.signal?String(S.signal):null,'
    'interrupted:!!S.interrupted,sandboxDenied:!!S.sandboxDenied,safeDeleteEvents:S.safeDeleteEvents}}'
)
NEW_ORCH = (
    'U&&B.push(U),'
    'W=describeCommandFailure({exitCode:L,signal:S.signal,'
    'interruptReason:S.interrupted?"abort":void 0,stderr:M,interpretation:$}),'
    '{content:B.length>0?B.join("\\n\\n"):`Command completed with exit code ${L}`,'
    '...(W?{error:W}:{}),'
    'rawResponse:{exitCode:L,signal:S.signal?String(S.signal):null,'
    'interrupted:!!S.interrupted,sandboxDenied:!!S.sandboxDenied,safeDeleteEvents:S.safeDeleteEvents}}'
)
patch("编排器结果路径加 error", OLD_ORCH, NEW_ORCH)

# ---------- 修复二：extractPersistedMcpUi 的 isError 判断补 exitCode ----------
OLD_ISERR = (
    '...p?.is_error===!0||"string"==typeof n.error?{isError:!0}:{}}}}'
)
NEW_ISERR = (
    '...p?.is_error===!0||"string"==typeof n.error'
    '||isRecord(p)&&null!=p.exitCode&&0!==p.exitCode&&p.interrupted!==!0?{isError:!0}:{}}}}'
)
patch("extractPersistedMcpUi isError 补 exitCode", OLD_ISERR, NEW_ISERR)

# ---------- 修复三：errorResult 补 renderer ----------
# 注意：这两处 errorResult 的模板字符串里是真实换行符（0x0A），不是 \n 字面量
OLD_ERR1 = (
    'errorResult(t,i,n=this.resolveBashValidationErrorCode(i)){'
    'return{content:`Command rejected: ${t}\nReason: ${i}`,error:i,'
    'rawResponse:{is_error:!0,tool_error_code:n,error:i}}}'
)
NEW_ERR1 = (
    'errorResult(t,i,n=this.resolveBashValidationErrorCode(i)){'
    'return{content:`Command rejected: ${t}\nReason: ${i}`,error:i,'
    'renderer:{type:"text",value:i},'
    'rawResponse:{is_error:!0,tool_error_code:n,error:i}}}'
)
patch("BashTool.errorResult 补 renderer", OLD_ERR1, NEW_ERR1)

OLD_ERR2 = (
    'errorResult(t,i){return{content:`Command: ${(0,pi.i5)(t)}\nError: ${i}`,error:i}}'
)
NEW_ERR2 = (
    'errorResult(t,i){return{content:`Command: ${(0,pi.i5)(t)}\nError: ${i}`,'
    'error:i,renderer:{type:"text",value:i}}}'
)
patch("PowerShellTool.errorResult 补 renderer", OLD_ERR2, NEW_ERR2)

with open(PATH, "w", encoding="utf-8", newline="") as f:
    f.write(src)

print(f"\n完成：{len(patches)} 处补丁，长度 {orig_len} -> {len(src)}")
