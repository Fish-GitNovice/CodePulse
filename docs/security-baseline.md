# 安全基线与能力边界

这份文档写给"用 CodePulse 干活的人"和"把 CodePulse 部署给别人用的人"。审计报告
（`docs/security-audit/`）回答"哪里有问题、怎么修"；这里回答"日常该注意什么、
哪些保证是真实的、哪些不是"。

结论先放前面：**权限系统是应用层审批，不是操作系统沙箱。** 确认框才是最后一道门，
黑名单、路径检查、只读识别都是降低"弹窗次数"和"误操作概率"的辅助手段。

---

## 1. 凭据：四个出口，缺一个都漏

密钥可能从四个地方离开本机，对应四道彼此独立的防线。只堵一处时链路仍然成立：

| 出口 | 防线 | 位置 |
| --- | --- | --- |
| 文件被 `read` | 内置 deny，不可被 `permissions.yaml` 覆盖 | `permission/rule.py::secret_file_reason` |
| 内容被工具输出带出 | 形态规则 + 已登记密钥值的掩码 | `secret_guard.py`，接入 `tool/files.py`、`tool/bash.py` |
| 子进程读到环境变量 | 白名单 / 凭据剔除 / 无人值守档 | `child_env.py`，接入 MCP、Hook、Skill、`run`、定时任务、LibreOffice、截屏终端 |
| 会话被导出或分享 | 导出时统一脱敏，并在产物里写明改写过 | `sessions.export_session` |

内置 deny 覆盖：项目内 `.codepulse/config.yaml`、`.env`（`.env.example/.sample/
.template/.dist` 放行）、`id_rsa/id_ed25519/id_ecdsa/private.key`。判定按"最终落到
哪个文件"做，`dir\file`、`config.yaml::$DATA`、末尾多余的点和空格都归一到同一名字。

子进程那一档分三层，按"这段代码是谁的"划分：不可信的第三方可执行代码拿白名单
环境；用户批准的命令拿"全继承但剔除凭据"；定时任务这类无人值守入口没有确认框，
只额外放行**配置里用 `${VAR}` 点名要的**变量。技术细节与验收方式见
[security-chain.md](security-chain.md)。

**不支持的事**：读取上述文件不会因为"看一眼结构"而放行。需要看配置就去设置界面。

### 明文密钥的处理口径

`config.yaml` 里写明文 `api_key` **不会导致应用拒绝启动**，而是：

1. 每次启动打一条 warning（`[config] warning: …是明文密钥`）；
2. 载入时把值登记进 `secret_guard`，此后任何工具输出里出现它都是 `[redacted]`；
3. 仍然建议迁移到 `${ENV_VAR}`——因为配置文件会被备份、同步、分享。

迁移方式：把 `api_key: sk-…` 改成 `api_key: "${MY_PROVIDER_KEY}"`，然后在启动环境
里设置该变量。导出到环境变量后，第三道防线（子进程白名单）会接管。

---

## 2. 哪些东西是明文的

会话正文、工具输出、定时任务、永久授权都是**明文**存在项目里的：

| 内容 | 位置 |
| --- | --- |
| 对话历史（含工具读到的文件片段） | `.codepulse/sessions/**/conversation.jsonl` |
| 定时任务定义与结果 | `.codepulse/tasks/` |
| "始终允许"的授权记录 | `.codepulse/permissions.local.yaml` |
| 本地账号库（`scrypt` 口令哈希） | `services/auth/local.sqlite3` |

### 项目不要放在同步盘里

代码首次写入会话时会检测已知同步目录（OneDrive、Dropbox、Google Drive、iCloud
Drive、坚果云、Yandex.Disk、pCloud、Synology Drive、Box Sync、Seafile），命中时打
一条 warning。这只是一句提示——写入行为不会改变，是否迁移由你决定。

理由：同步盘会把上面这些文件上传到云端、分发到每一台登录设备。对话里可能包含
读过的配置文件片段、内部文档正文、调试日志。加密解决不了这件事（密钥也得同步），
选对目录才能。

### `local.sqlite3` 是开发产物

`services/auth/local.sqlite3` 含账号与口令哈希，已被 `.gitignore` / `.dockerignore`
排除。口令是 `scrypt` 哈希，泄露不会直接还原明文，但仍应视为敏感文件：**不要随
项目目录一起打包分发**。

---

## 3. 权限模型：确认框是最后一道门

### 危险命令黑名单是启发式的

`permission/blacklist.py` 用正则识别 `rm -rf`、`format`、`dd` 之类，`permission/
commands.py` 用白名单判断"只读命令"。两者都可以被构造变形绕过——`rm -r -f`、变量
拼接、`find -delete`、脚本文件内部再调用。**绕过的后果是"落回询问"，不是"直接执行"**，
所以不要把它当沙箱，也不要因为"看起来是只读命令"就跳过确认。

### 全部访问模式下确认框不再出现

`bypassPermissions`（界面上的"完全访问"）会跳过所有询问。此时仍然生效的只有硬编码
的那几条：凭据文件 deny、浏览器落盘的系统持久化目录拒绝、静态预览的路径约束。

### 已信任的扩展拿到的是当前用户的全部能力

MCP server、Hook 脚本、Skill 工具都跑在本机、以当前用户身份、能读写任何该用户能
读写的文件。信任门只保证"第一次运行时你确认过它的定义"，不提供运行时隔离：一个
被确认过的 MCP server 后续从网络拉取新代码，行为可以变化。

### 四条项目级信任门

| 通道 | 首次确认 | 记录位置 | 改动后 |
| --- | --- | --- | --- |
| MCP server | 配置指纹 | `~/.codepulse/mcp_trust.yaml` | 重新询问 |
| Hook | 动作指纹 | `~/.codepulse/hook_trust.yaml` | 重新询问 |
| Skill | 正文 + mode + 工具 | `~/.codepulse/skill_trust.yaml` | 重新询问 |
| Agent 定义 | 正文 + 全部行为字段 | `~/.codepulse/agent_trust.yaml` | 重新询问 |

前三条的确认入口是 `/skill allow <名称>`（Skill）与界面上的 hook/MCP 提示；Agent 定义
用 `/agents` 查看待确认清单、`/agents allow <名称>` 确认。

**项目定义不能覆盖内置角色**（Explore / Plan / general-purpose）：这条比信任门更硬，
同名定义会被直接丢弃并打 warning。理由不是"内置的更安全"，而是两个同名角色并列时，
用户无法分辨自己点的是哪一个。

---

## 4. 本机服务的边界

| 服务 | 绑定 | 访问控制 |
| --- | --- | --- |
| 账号服务 | `127.0.0.1` | Host 白名单 + CSRF + 限流（DB 级，跨 worker） |
| 静态预览 | `127.0.0.1`（随机端口） | Host 白名单 + 禁目录列举 + 禁点文件 |
| 自动化调度 | `127.0.0.1`（随机端口） | 令牌（`endpoint.json`，仅当前账户可读） |

静态预览的 Host 校验是防 DNS 重绑定的：恶意页面把自己的域名解析到 `127.0.0.1`，
浏览器就会认为它与预览服务同源。只接受 `127.0.0.1:<port>` 与 `localhost:<port>`
两个 Host 值。

Windows 上 `endpoint.json` 用 `icacls` 裁掉继承、只授当前账户；`chmod 600` 在
Windows 上是空操作，不能当作保护。

---

## 5. 浏览器与预览的边界

- 内嵌 WebEngine 关闭 `LocalContentCanAccessFileUrls` / `LocalContentCanAccessRemoteUrls`
  / `JavascriptCanOpenWindows`。`file://` 页面（静态服务起不来时的退化路径）额外
  禁用 JavaScript——纯 HTML/CSS 仍可看，脚本没有读文件的入口。
- `browser` 的下载与截图落盘：项目外路径会弹确认（与 `write` 同语义）；登录启动项、
  `System32`、`/etc/cron.d`、`~/.config/autostart` 等持久化位置**直接拒绝**，不弹确认。
- 预览里的页面来自项目文件或网络，视为不可信内容；不要在其中粘贴真实凭据。

---

## 6. 外部文档解析

PDF 的结构解析（打开、解密、构建页树、数页数）在**子进程**里做，硬超时 20 秒，
超时直接 kill。原因是 `pypdf` 的这几段循环不响应取消标志，几 KB 的构造文件就能让
调用线程卡住；Python 线程无法被强制打断，只有独立进程能被终止。

已升级到 `pypdf>=6.21.4`（覆盖 CVE-2026-119203~119209），`soupsieve>=4.0.0`（ReDoS）。

`document_layout` 里的 `PdfReader` 是唯一没有隔离的调用点：它解析的是本机
LibreOffice 转换生成的 PDF，不接受外部输入，因此不在同一条风险路径上。

---

## 7. 已知不做的（不要误以为已排除）

- 权限系统不是 OS 沙箱：`bypassPermissions`、已信任的扩展仍具备当前用户全部能力。
- 会话内容不加密（可选加密未实现，只有同步目录提示）。
- 危险命令识别是启发式，会被绕过（后果是落回询问）。
- 未做公网部署渗透、非 Windows 平台验证、第三方二进制逆向。
- 依赖扫描只反映查询时刻的公告库，未知漏洞与 0day 不在其中。

---

## 相关文档

- **安全链路（维护者视角：范围、接口、依赖、验收）**：`docs/security-chain.md`
- 审计报告（按风险等级、含复现与修复状态）：`docs/security-audit/`
- 权限模式说明：`docs/permission-modes.md`
- 账号与部署：`docs/account-local.md`、`docs/account-production.md`
