# 正式账号服务：Django + PostgreSQL + HTTPS

桌面端点击「登录」后仍直接打开系统浏览器，继续使用已经确认的登录页和动画。
正式后端位于 `services/auth/`，与桌面依赖隔离；`codepulse.account.server` 继续只用于本机参考验证。

本电脑已安装的独立 PostgreSQL 服务、自启动、备份和 Navicat 用法见 [本机账号服务](account-local.md)。
它采用仅回环访问的本机配置，和下述公网 HTTPS 生产部署配置分别管理。

## 组件职责

```text
CodePulse 桌面 / 系统浏览器
             │ HTTPS
             ▼
        Caddy（TLS）
             │ 私有容器网络
             ▼
   Django + Gunicorn（两个 worker）
             │ 私有容器网络
             ▼
        PostgreSQL 17
```

Navicat 是管理客户端，可以通过 SSH 隧道管理 PostgreSQL。应用运行时不依赖 Navicat。
聊天记录、工作区与本机设置继续留在桌面本地；正式账号、浏览器会话、登录票据、
令牌摘要及限流计数进入服务端数据库。浏览器和桌面都不直接连接数据库。

## 当前实现

- Django 5.2 系列的用户、密码哈希升级、数据库会话、CSRF、登录时会话轮换和安全中间件。
- 保留 `/sso/authorize`、`/sso/api/*` 和 `/v2/plugin/*` 接口；页面、样式、字体和动画共用桌面项目的资产。
- 每次登录的客户端随机生成秘密，只提交 SHA-256 摘要；轮询通过 `X-Login-Verifier` 证明持有秘密。
  秘密不进入浏览器 URL。此接口兼容原有轮询流程，**属于 CodePulse 自有协议，不是 OIDC 提供方**。
- 访问令牌 15 分钟，刷新令牌族最长 30 天。刷新轮换旧凭证；重用旧刷新令牌吊销整个令牌族。
  数据库保存令牌摘要。为支持短期幂等轮询，票据保存加密的令牌响应，过期清理或轮换时删除。
- PostgreSQL 行锁串行化同一用户的签发、刷新、吊销；注册与登录限流计数由数据库统一维护。
- 注册只需用户名、邮箱和密码；不发送任何验证码。邮箱只检查格式及唯一性，不验证归属。
- 不提供仅凭未验证邮箱重置密码的接口；密码维护由管理员执行。
- 浏览器「保持登录」选中时 Cookie 最长 30 天，否则为浏览器会话 Cookie。
- 生产启动要求 PostgreSQL、HTTPS origin 和随机服务密钥；不依赖短信或邮件发送服务。
- 数据库端口只绑定服务器回环地址，应用端口仅供代理访问。默认不记录访问 URL，避免票据进入访问日志。

目前只实现真实个人账号，未实现企业成员管理或外部 OIDC 登录；正式服务不会提供参考服务中的演示企业身份。

## 本机验证

独立环境安装依赖（以下命令在项目根目录执行）：

```powershell
python -m venv services/auth/.venv
services/auth/.venv/Scripts/python.exe -m pip install -r services/auth/requirements.txt
$env:AUTH_ENV = 'development'
services/auth/.venv/Scripts/python.exe services/auth/manage.py migrate
services/auth/.venv/Scripts/python.exe services/auth/manage.py runserver 127.0.0.1:8766
```

开发环境无数据库 URL 时使用独立的 `services/auth/local.sqlite3`。此模式只供本机功能检查，
不能用于验证 PostgreSQL 行锁或并发能力，也不自动迁移或修改现有本地账号库。
客户端测试时临时设置 `CODEPULSE_AUTH_ENDPOINT=http://127.0.0.1:8766`，随后从同一进程环境启动桌面端。

测试：

```powershell
$env:AUTH_ENV = 'test'
services/auth/.venv/Scripts/python.exe services/auth/manage.py test auth_service
# Docker 运行后，使用独立临时 PostgreSQL 容器测试，包括真实并发测试；结束自动停止容器。
services/auth/.venv/Scripts/python.exe services/auth/verify_postgres.py
```

## 正式部署

需要实际服务器、域名解析及 80/443 入站访问。示例域名不提供登录服务。

1. 在服务器准备 Docker Compose，复制 `deploy/auth/.env.example` 为同目录 `.env`。
2. 填写域名、HTTPS origin、随机服务密钥、数据库密码。
   数据库 URL 的密码需要 URL 编码，并与 `POSTGRES_PASSWORD` 保持一致。
3. 在项目根目录运行：

```bash
docker compose --project-directory deploy/auth up --build -d
docker compose --project-directory deploy/auth exec app python manage.py check --deploy --fail-level WARNING
curl --fail https://你的认证域名/health
```

数据库就绪后，独立迁移任务成功退出才会启动应用；代理等待应用健康。Caddy 根据实际域名申请证书。
`AUTH_TRUST_PROXY=1` 只用于此应用无公网端口、代理覆盖转发头的拓扑；直接暴露 Django 时不要启用。
若改用云 PostgreSQL，请替换数据库 URL、配置供应商要求的 TLS 参数，并调整 Compose 中的 `db` 依赖。

校验通过后，将客户端 `account/auth.json` 的 `endpoint` 改为实际 HTTPS origin，重启客户端。
不用打开 Navicat，客户端也应能注册、登录和续期。

### 在 Navicat 里管理

新建 PostgreSQL 连接，数据库主机填 `127.0.0.1`，端口填 `.env` 的 `AUTH_DB_LOCAL_PORT`（默认 `5432`），
数据库 `codepulse_auth`，用户 `codepulse`，密码填实际数据库密码。
在 Navicat 的 SSH 页启用隧道，填写实际服务器地址、SSH 用户及私钥或 SSH 密码。
这里的数据库回环地址是相对于 SSH 服务器而言；数据库无需开放公网端口。
普通账号管理用专门的受限数据库用户，部署用的数据库所有者账号仅用于迁移和维护。

## 迁移现有本地账号

先备份现有 `users.sqlite3`，把一致性副本安全复制到服务器，再只读挂载给一次性容器。
命令默认预览；只有 `--apply` 写入目标数据库。源数据库以只读方式打开，所有账号冲突会回滚整个导入。

```bash
# 把绝对路径替换成服务器上的实际备份路径。
docker compose --project-directory deploy/auth run --rm --no-deps \
  -v /absolute/backup/users.sqlite3:/import/users.sqlite3:ro \
  app python manage.py import_local_accounts /import/users.sqlite3
# 检查预览后，同一命令末尾加 --apply 执行导入。
```

保留原有 uid、用户名和密码哈希；旧手机号归档到 legacy_phone，仅供历史数据保留，不参与登录。新账号保存邮箱，不需要找回明文密码。
首次成功登录自动将旧 scrypt 表示升级到 Django 当前哈希格式。
跳过参考服务的固定演示账号 `u-1001` / `u-2002`，避免把公开测试密码带到正式环境。
不会迁移演示企业、旧内存令牌或浏览器会话；切换后需要重新登录。

## 备份、更新和恢复

每天备份 PostgreSQL，并把备份加密复制到另一台机器或对象存储。与数据库分开安全备份 `.env` 中的服务密钥。
服务密钥丢失会让现有浏览器会话和短期加密票据失效，应安排重新登录。

```bash
# Linux 服务器执行，备份文件包含个人信息和密码哈希，应限制访问权限。
umask 077
docker compose --project-directory deploy/auth exec -T db \
  pg_dump -U codepulse -d codepulse_auth -Fc > codepulse-auth-backup.dump
# 在隔离的空数据库中演练恢复，再确认账号数量与登录功能。
# pg_restore --exit-on-error --no-owner --dbname=<隔离数据库> codepulse-auth-backup.dump
```

不要把 `docker compose down -v` 当作升级命令，它会删除数据库卷。
更新前备份，重新构建应用并执行迁移；数据库和代理主版本升级需另行验证。
示例镜像跟随 PostgreSQL 17 与 Caddy 2 的维护更新，依赖采用版本范围；正式发布时应记录解析后的版本和镜像摘要。

清理任务每小时删除过期票据、限流记录、刷新期限结束的令牌及过期会话。
监控至少覆盖 `/health`、容器重启、数据库磁盘、备份成功与登录失败率。
首次上线前需在实际域名完成注册、用户名及邮箱密码登录、续期、登出和服务重启恢复检查。
