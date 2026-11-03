# 账号 SSO 完整链路

正式账号后端及 PostgreSQL 部署见 [account-production.md](account-production.md)。本页第 6 节描述的是本机参考服务。

桌面端的账号体系：**外部浏览器 SSO 登录 → 令牌轮询 → 字段级加密落盘 → 后台自动续期 → 401 兜底 → 多账号切换**。

## 1. 链路总览

```
启动 (desktop_launch.main)
  ├─ SingleInstance 守卫          第二实例 → 唤醒旧窗口后退出
  ├─ AccountStore()               建账号层（配置目录 / 密钥环 / 会话存储）
  ├─ startup_account(accounts)    已有会话 → 恢复登录；否则以游客身份继续
  └─ desktop_glass.main(account_store=…)   主窗口按当前身份目录构建

账号菜单 → 登录
  └─ desktop_login.BrowserLogin   后台申请票据 → 直接打开系统浏览器
        └─ 后台轮询授权结果 → 保存会话 → 按账号目录重建主窗口
```

登录成功后浏览器侧只出现一次授权页；令牌、账号、账号列表都由桌面端轮询拿回，
URL 只携带一次性票据；访问令牌通过认证接口的 HTTP 响应返回。

## 2. 协议（account/protocol.py）

`AuthConfig` 从 `<config>/account/auth.json` 读取端点配置
（`endpoint` / `prefix` / `platform` / `interval` / `timeout`），可用环境变量覆盖。
`ExternalLinkAuthProvider` 按以下步骤跑完整链：

| 步骤 | 端点（默认 prefix `/v2/plugin`） | 说明 |
| --- | --- | --- |
| state 申请 | `POST /auth/state` | 生成登录票据 |
| 浏览器授权 | `<sso>/sso/authorize?state=…` | `webbrowser.open`，失败提示检查默认浏览器并重试 |
| 令牌轮询 | `GET /auth/token?state=…` | 1s 间隔，业务码 `11217`=继续等，300s 超时 |
| 账号上下文 | `GET /login/account` | 业务码 `12151`=未就绪 |
| 账号列表 | `GET /accounts` | `pluginEnabled` 过滤出可切换身份 |
| 续期 | `POST /auth/token/refresh` | 令牌轮换 |
| 登出 | `POST /auth/logout` | 服务端吊销 |

登录步骤事件依次为 `state_request → state_received → browser_open → polling_start →
token_received → account_received → completed`；失败经 `classify_failed_step` 归因
（浏览器未开 / 网络不通 / 服务端拒绝 / 超时 / 用户取消），`error_text` 给出可读文案。

## 3. 加密落盘（account/crypto.py + storage.py）

- `Keyring`：数据密钥环，密钥本体用 **DPAPI**（`Protector`，`CRYPTPROTECT_UI_FORBIDDEN`）包裹后落盘，换机器/换用户自动失效。
- `FieldCodec`：AES-256-GCM **字段级** AEAD，envelope 形如
  `{suite, keyId, nonce, authTag, ciphertext}`；AAD 绑定
  `purpose + resourceId + fieldPath`，**跨字段搬运密文必然解密失败**。
- `FileSessionStorage`：`<config>/account/auth/<id>.info`，
  - 原子写（tmp + replace + 重试）、跨进程文件锁、revision 防并发；
  - 登出先写 `.logged-out` 标记（崩溃中断也表现为已登出），成功后清文件、留 `*.info` 备份；
  - 解密失败（密钥不匹配）→ 隔离文件、返回 `None`，提示重新登录；
  - `SessionWatcher` 目录监听（指数退避），另一实例写入时回调。

## 4. 会话管理（account/manager.py）

`AuthManager` 是内存真源 + 四个 revision（auth_operation / ui / storage / transport），
旧操作用旧 revision 提交时直接丢弃。

- **自动续期**：到期前 1 天触发 + 确定性抖动；剩余不足 1 天改 5 分钟节拍；
  最小间隔 15s；定时器单段不超过约 49 天（Windows 线程 wait 上限），一年期令牌分段睡。
- **单飞**：并发刷新只放一个进闸，其余最多等 30s 拿结果。
- **跨进程续期**：同一加密会话目录共用独立续期锁；获得锁后重读已轮换凭证，避免重放旧刷新令牌。退出标记不需要等网络续期完成。
- **提交校验**：保存时在文件锁内同时核对版本和退出标记；旧登录/刷新结果不能清除新的退出标记，也不能把与缓存不同的账号报告为登录成功。
- **不变量**：刷新后 uid/type/enterpriseId 变化 → 拒绝提交并广播 `session_expired`。
- **401 兜底**：`handle_unauthorized` 过滤三类误报（令牌不一致、端点不匹配、白名单路径），
  真正的 401 → 刷新 → 原请求重试一次；刷新也 401 → 广播过期。
- `request()` 是业务调用的唯一入口：身份头注入 + 401 兜底都在这一层。

## 5. 桌面接线

- `account/store.py` `AccountStore`：门面。`store.auth` 懒建 `AuthManager`，
  `current()/accounts()/home_for()/activate()/deactivate()` 维护
  `users/<uid>/` 目录隔离与游客目录种子。
- `desktop_login.py`：`BrowserLogin` 控制器，不创建登录弹窗。点击菜单里的「登录」
  后直接打开系统浏览器，后台线程轮询授权；成功后通过 Qt 信号交回账号。
  等待时再次点击会重开同一授权链接，1 秒内的连续点击合并，不额外申请票据。
  账号菜单始终只保留「登录 / 设置 / 帮助与建议」，等待状态显示在身份卡副标题，
  不增加登录操作项。默认浏览器打开失败时保持轮询，提示检查默认浏览器后再次
  点击「登录」，重开原授权页。同步账号阶段禁用重开链接，结束后清除链接。
  失败后可重新登录；关窗会取消在途登录。
- `AccountSessionEvents` 将刷新线程的账号变更和会话过期事件转发到界面线程，
  关窗时解除订阅。过期时提示重新登录，保留当前工作。
- `desktop_account.py`：账号胶囊 / 弹出菜单（个人资料、切换账号、设置、帮助、退出）/
  切号对话框。多身份才显示「切换账号」。「个人资料」不再另开弹窗，而是跳到设置里的
  个人资料分类（`desktop_profile_page.py`）。
- `desktop_glass.py`：`sign_in` / `sign_out` / `switch_account` 接 AuthManager；
  登出先走 `.logged-out` 标记，成功后按新身份重建窗口。
  浏览器授权完成时若仍有回复、后台命令或子任务在运行，推迟账号目录切换，
  结束后自动切换并激活客户端窗口。登录态无法加密保存时仅保留内存会话，
  明确提示重启后需重新登录。

轮询遇到短暂网络故障或 HTTP 429/500/502/503/504，采用 0.5/1/2 秒退避，
单次失败最多重试 3 次；持续故障结束本次登录，允许用户重试。
只有幂等的令牌、账号轮询自动重试；申请票据、刷新与切号请求不自动重放。
等待期限使用单调时钟，系统校时不会延长或缩短等待期。

## 5.1 与参考报告的对应

实现参考用户提供的 `workbuddy-login-rea-report.md` 中的协议与会话管理结构：

| 报告中的行为 | CodePulse 的实现 |
| --- | --- |
| 外部浏览器 SSO + 一次性 state + 后台轮询 | 相同流程；入口直接打开浏览器，不创建登录弹窗 |
| 默认 1 秒轮询、300 秒超时 | 保留默认值，允许通过登录配置调整 |
| 浏览器打不开仍保持轮询 | 保持原轮询；检查默认浏览器后点「登录」重开原链接，按本产品交互要求不增加复制/取消菜单 |
| loginSessionId + deviceNonce | 重试复用追踪 ID，取消后新建；使用本机随机设备标识 |
| 会话版本防止旧请求覆盖新操作 | 提交前同时校验版本和取消事件 |
| 加密会话、登出标记、刷新单飞和身份一致性 | 由 account 子包实现；UI 接收会话过期事件 |
| Renderer / preload / IPC / Main 分层 | 对应 Qt 信号 / 后台协议线程 / AuthManager，无需 Electron IPC |

报告列出的 WorkBuddy 域名、认证 ID、platform 和原生密钥机制属于该产品配置，
不直接套入 CodePulse。此实现不读取或迁移 WorkBuddy 的本机会话与密钥文件。
报告未给出网页 SSO 内部实现和服务端身份校验规则。CodePulse 的本机账号校验、
注册和密码登录由下面的参考服务实现；注册使用用户名、邮箱和密码，不包含验证码。

## 6. 参考服务端（account/server.py）

标准库 `ThreadingHTTPServer`，实现上表全部端点和 `/sso/authorize` 浏览器页面，
支持令牌轮换、logout 吊销、企业切换、`pending_polls` 中间态（供测试观察轮询）。
浏览器页采用用户提供的 `codepulse (2).html` 和录屏中的玻璃卡片、双层边框、输入框、
蓝色渐变按钮和两种主题。保留默认的丝绸极光背景；按后续要求移除背景切换和声音按钮，
右上角只显示「白昼 / 暗夜」。默认暗色，选择的主题保存在本机。
样式、脚本和 Inter / Noto Sans SC / JetBrains Mono 字体均随项目提供，无需在线 CDN。

动效沿用原稿：8 秒边框流光、9 秒呼吸光晕、3.2 秒心电图、鼠标跟随光斑和轻微倾斜、
300ms 滑块、340ms 表单模糊/位移转场及高度伸缩、
按钮悬停扫光和按下反馈、输入聚焦及注册后的绿色回填脉冲。
鼠标跟随使用未倾斜的卡片布局坐标，底角不会因自身变形反复偏移；轻微倾斜带缓动并在移开后归位。
表单高度变化、窗口缩放或滚动时重新计算光斑位置。页面网格亮度和极光扰动随鼠标移动，
绘制步进按时间计算，减少不同刷新率的速度差异；后台恢复后不会跳过整段背景动画。
按用户对动效的明确要求，本登录页默认使用完整动画，不修改 Windows 或浏览器设置。
CSS 与 JS 共用页面动效策略，系统减少动画不再意外关闭 Logo、转场、鼠标光斑及背景。
在授权 URL 追加 `&motion=system` 可跟随系统偏好，`&motion=reduce` 可显式关闭运动；
参数只控制本页外观，不改变账号授权。桌面鼠标交互依据实际悬停能力启用，不按窗口宽度判断。
后台标签暂停 Canvas 绘制；WebGL 上下文恢复后继续绘制。
手机界面无横向溢出，隐藏表单不会进入键盘焦点顺序。

```bash
# 启动并把 auth.json 指到本地端点
python -m codepulse.account.server --port 8765 --write-config
```

首次使用填写 2–20 位用户名、邮箱及至少 8 位密码即可注册；支持用户名或邮箱配密码登录。
按用户要求，手机与邮箱均不接收验证码，邮箱只作为未验证的账号资料保存。
短信登录、获取验证码以及免密码找回入口和接口均已删除。
「保持登录」控制参考服务 Cookie 是 1 小时持久 Cookie 还是随浏览器会话结束。
注册本身不授权客户端，注册后仍需输入密码登录并批准当前票据。
浏览器已有登录态时，身份选择页在「授权并继续」下提供「切换账号登录」和「注册账号」。
这两个入口保留当前尚未完成的客户端票据，新账号验证成功后完成本次登录；授权提交期间禁用切换入口，失败后可重试。

`web_accounts.py` 用 SQLite 保存账号，密码以随机盐 + scrypt 哈希保存；默认数据库为
`<CODEPULSE_HOME>/account/server/users.sqlite3`（可用 `--users-db` 指定）。账号在服务重启后
保留；浏览器会话和客户端令牌在内存中，重启后需要重新登录。
浏览器 localStorage 保存外观偏好以及最多五个已登录账号的显示资料（昵称、邮箱、用户名、UID），不保存密码或客户端令牌。
取消保持登录时，账号资料仅存入 sessionStorage。下拉选择其他账号必须重新输入密码，
`browser-login` 只改变浏览器会话，不会修改已经授权的客户端票据；`codepulse://connect` 触发新的客户端证明与票据交换。

演示账号默认关闭。仅在本机调试时加 `--demo-accounts` 创建 `admin` 和 `王小明`
（演示密码 `123456`）；`admin` 验证密码后可以选择个人/企业身份。
注册账号不能选择其他用户的企业。`allow_test_auth=True` 只供进程内协议测试，
CLI 不提供此选项；默认的 `auto=1` 和旧表单不能绕过账号验证。
演示账号和测试授权模式禁止绑定公共接口。

浏览器接口为 `POST /sso/api/{register,login,browser-login,authorize,logout}`，
使用 HttpOnly/SameSite 浏览器 Cookie、CSRF 令牌、Host/Origin 校验及同源 CSP。
密码错误统一提示，连续失败会限流。身份选择必须属于已验证用户；票据批准后不能换人。
客户端重复轮询幂等取回同一令牌，账号上下文必须与该票据签发的令牌匹配。
浏览器「退出浏览器账号」只清浏览器会话，客户端退出仍走 `/auth/logout` 吊销令牌。

**换到真实后端时只改 `<config>/account/auth.json` 的 `endpoint`/`prefix`，客户端代码零改动。**

Windows 默认配置路径为 `%USERPROFILE%\.codepulse\account\auth.json`；
设置了 `CODEPULSE_HOME` 时使用该目录下的 `account/auth.json`。例如：

```json
{
  "endpoint": "https://auth.example.com",
  "prefix": "/v2/plugin"
}
```

将示例域名替换为实现此 SSO 协议的实际服务地址，修改后重启客户端。
`CODEPULSE_AUTH_ENDPOINT` 环境变量的优先级高于配置文件。

默认端点是 `http://127.0.0.1:8765`。本地开发需保持参考服务运行，
再从桌面端发起浏览器登录。本机参考服务用于开发验证；公网部署仍需正式后端、HTTPS、
持久化的会话与令牌管理。
连接本机端点失败时，客户端通过现有状态提示告知检查本地服务和登录地址；
远端连接失败提示检查网络。错误和等待状态均不弹出登录对话框；
关窗或重试后的旧请求回调不会覆盖当前界面。

## 7. 测试

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_account_crypto.py` | 密钥环、DPAPI 包裹、AAD 跨字段拒绝 |
| `tests/test_account_storage.py` | 原子写、revision、登出标记、隔离、监听 |
| `tests/test_account_protocol.py` | 端到端：state→授权→token→account→accounts、刷新、切号、登出、错误分类 |
| `tests/test_account_web.py` | 用户名/邮箱注册登录、密码哈希持久化、旧库迁移、Cookie 有效期、限流、身份归属、CSRF、失效票据、旧验证码接口移除 |
| `tests/test_account_web_browser.py` | 真实 Chromium 注册→登录→桌面回传/加密恢复/续期、邮箱登录、主题、手机布局、输入反馈和动画、WebGL 恢复、断网重试与防重复提交 |
| `tests/test_auth_manager.py` | 刷新窗口/单飞/不变量/401 兜底/取消 |
| `tests/test_account_store.py` | 门面、目录隔离、迁移 |
| `tests/test_desktop_login.py` | 浏览器直达登录、无弹窗、取消及完整授权回传 |
| `tests/test_desktop_account.py` | 胶囊/菜单/切号/个人资料（落在设置分类上、只读、长路径单行、未登录空状态） |
| `tests/test_desktop_launch.py` | 启动分流：游客 / 已登录 / 会话失效 |
