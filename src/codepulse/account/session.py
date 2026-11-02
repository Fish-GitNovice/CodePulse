"""会话与凭证的数据模型：令牌、账号档案、以及「这算不算登录成功」的判定。

这一层刻意不碰网络、不碰磁盘、不碰 Qt —— 它是 :mod:`codepulse.account.protocol`
（怎么拿到凭证）、:mod:`codepulse.account.storage`（怎么存住凭证）与界面之间的
共同语言，所以任何一处对「会话长什么样」的误解都会在这里暴露成类型错误，而不是
在某个远程请求的 401 里。

三个事实决定了这里的设计：

* **凭证是不透明串**。客户端不解析、不验签 ``access_token``，也不假设它是 JWT：
  只比较是否存在、是否过期。令牌格式由服务端演进，客户端跟着服务端走。
* **过期不等于未登录**。``has_usable_token()`` 只看访问令牌是否为空；过期由刷新
  和 401 兜底。把「过期」当成「未登录」会在每次跨天启动时把用户踢回登录页。
* **身份是三元组**。``uid + account_type + enterprise_id`` 才能唯一确定一个人
  在某家企业下的身份；同一个人换企业是一份**不同的**本地数据目录，否则企业 A 的
  会话与信任决定会漏到企业 B 里。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field, replace
from typing import Any, Iterable

# 刷新提前量：到期前 1 天开始续。留这么宽是因为产品令牌有效期以「天」为单位，
# 而机器可能休眠数天；提前量太小会出现「睡醒就过期」。
REFRESH_LEAD_SECONDS = 86_400
# 剩余不足一天时的兜底窗口：5 分钟一续，避免最后一天里反复失败。
REFRESH_FALLBACK_SECONDS = 300
# 抖动：把大量客户端的刷新时刻打散，避免整点撞在服务端同一秒。
REFRESH_JITTER_SECONDS = 600
# 定时器最短延迟：到期时间已经过去时不要立刻触发（会造成刷新风暴）。
MIN_REFRESH_DELAY_SECONDS = 15


# ── 错误 ────────────────────────────────────────────────────────────────
class AuthError(RuntimeError):
    """认证链路的所有错误基类。界面按 ``kind`` / ``code`` 选文案。"""

    kind = "unknown"

    def __init__(self, message: str = "", *, code: int | None = None):
        super().__init__(message or self.kind)
        self.code = code


class SignError(AuthError):
    """服务端明确拒绝了这次登录（业务码非 0 且不是「未完成」）。"""

    kind = "server"


class SignIpLimitError(SignError):
    """服务端按 IP 限流（业务码 10081）。"""

    kind = "ip_limit"


class SignLicenseError(SignError):
    """License 类错误（12005 / 11212 / 11216），服务端 msg 直接展示。"""

    kind = "license"


class SignTimeout(AuthError):
    """等授权超时：用户在浏览器里没有完成登录。"""

    kind = "timeout"


class SignCanceled(AuthError):
    """用户主动取消（关窗 / 点了重试）。"""

    kind = "canceled"


class BrowserOpenError(AuthError):
    """系统浏览器没能打开。不终止流程：用户还能复制链接手工打开。"""

    kind = "browser"


class UnreachableError(AuthError):
    """连不上认证服务（DNS/连接/超时）。"""

    kind = "network"


class LocalServiceUnavailableError(UnreachableError):
    """连接本机认证端点失败，需要检查本地服务或端点配置。"""

    kind = "local_service"


class UnauthorizedError(AuthError):
    """刷新被判无效，或刷新后身份上下文变了。会话已不可信。"""

    kind = "unauthorized"


class KeyMismatchError(AuthError):
    """密文的 ``keyId`` 与当前数据密钥不一致：换过机器或密钥环被重置。"""

    kind = "key_mismatch"


# ── 令牌 ────────────────────────────────────────────────────────────────
def _pick(data: dict, *names: str, default: Any = "") -> Any:
    """按顺序取第一个存在的键。

    同时接受 ``access_token`` 与 ``accessToken``：本项目自己的服务端用前者，
    而 ``docs/account-sso.md`` 记录的上游实现用后者。指向上游端点时不至于因为
    命名差异把令牌读成空串——那会表现为「登录成功但立刻又要求登录」。
    """
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return default


@dataclass
class AuthTokens:
    """一次授权换来的凭证及其时间边界。"""

    access_token: str = ""
    refresh_token: str = ""
    token_type: str = "Bearer"
    expires_in: int = 0
    refresh_expires_in: int = 0
    session_state: str = ""
    scope: str = ""
    domain: str = ""
    last_refresh_time: float = 0.0
    expires_at: float = 0.0
    refresh_expires_at: float = 0.0

    # ── 构造 ────────────────────────────────────────────────────────────
    @classmethod
    def from_payload(cls, data: dict, *, now: float | None = None) -> "AuthTokens":
        """从 ``/auth/token`` 的 ``data`` 组装，并按 ``expiresIn`` 折出绝对时刻。

        服务端只给相对秒数；客户端必须自己折算，否则「重启后还剩多久」无从判断。
        """
        now = time.time() if now is None else now
        expires_in = int(_pick(data, "expires_in", "expiresIn", default=0) or 0)
        refresh_in = int(_pick(data, "refresh_expires_in", "refreshExpiresIn",
                                default=expires_in) or 0)
        return cls(
            access_token=str(_pick(data, "access_token", "accessToken")),
            refresh_token=str(_pick(data, "refresh_token", "refreshToken")),
            token_type=str(_pick(data, "token_type", "tokenType", default="Bearer") or "Bearer"),
            expires_in=expires_in,
            refresh_expires_in=refresh_in,
            session_state=str(_pick(data, "session_state", "sessionState")),
            scope=str(_pick(data, "scope")),
            domain=str(_pick(data, "domain")),
            last_refresh_time=now,
            expires_at=now + expires_in if expires_in else 0.0,
            refresh_expires_at=now + refresh_in if refresh_in else 0.0,
        )

    def renewed(self, data: dict, *, now: float | None = None) -> "AuthTokens":
        """刷新的结果。服务端可能不回 ``refresh_token``（不轮换），沿用旧的。"""
        fresh = AuthTokens.from_payload(data, now=now)
        if not fresh.refresh_token:
            fresh.refresh_token = self.refresh_token
        if not fresh.domain:
            fresh.domain = self.domain
        if not fresh.session_state:
            fresh.session_state = self.session_state
        return fresh

    def moved_to_domain(self, domain: str) -> "AuthTokens":
        return replace(self, domain=domain) if domain and domain != self.domain else self

    # ── 判定 ────────────────────────────────────────────────────────────
    def has_usable_token(self) -> bool:
        """「已登录」的唯一判据：访问令牌非空。

        刻意不看 ``expires_at``：过期令牌仍然是「有会话」，该做的是刷新。
        """
        return bool(self.access_token)

    def access_expired(self, now: float | None = None) -> bool:
        if not self.expires_at:
            return False
        return (time.time() if now is None else now) >= self.expires_at

    def refresh_expired(self, now: float | None = None) -> bool:
        if not self.refresh_expires_at:
            return False
        return (time.time() if now is None else now) >= self.refresh_expires_at

    def refresh_delay(self, now: float | None = None) -> float:
        """距离「该续一次了」还有多少秒。

        规则（与上游实现一致）：基准是「到期前 1 天」，从最后一次刷新算起；
        剩余寿命已经不足 1 天时改用 5 分钟一续。抖动只加在基准上，且用确定性
        的派生值而不是随机数——同一份会话在重启后应算出同样的计划，否则每次
        启动都会把刷新时刻往后推一点，最终永远刷不到。
        """
        now = time.time() if now is None else now
        if not self.expires_at:
            return MIN_REFRESH_DELAY_SECONDS
        remaining = self.expires_at - now
        half = REFRESH_JITTER_SECONDS / 2
        window = REFRESH_FALLBACK_SECONDS
        if remaining > REFRESH_LEAD_SECONDS:
            window = self.expires_at - REFRESH_LEAD_SECONDS - now
        else:
            half = 60
        jitter = (int.from_bytes(hashlib.sha256(self.access_token.encode()).digest()[:4], "big")
                  % int(half * 2)) - half if half else 0
        return max(MIN_REFRESH_DELAY_SECONDS, window + jitter)

    # ── 序列化 ──────────────────────────────────────────────────────────
    def to_dict(self) -> dict:
        return {
            "access_token": self.access_token, "refresh_token": self.refresh_token,
            "token_type": self.token_type, "expires_in": self.expires_in,
            "refresh_expires_in": self.refresh_expires_in,
            "session_state": self.session_state, "scope": self.scope,
            "domain": self.domain, "last_refresh_time": self.last_refresh_time,
            "expires_at": self.expires_at, "refresh_expires_at": self.refresh_expires_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AuthTokens":
        data = data or {}
        return cls(
            access_token=str(data.get("access_token", "")),
            refresh_token=str(data.get("refresh_token", "")),
            token_type=str(data.get("token_type", "Bearer") or "Bearer"),
            expires_in=int(data.get("expires_in", 0) or 0),
            refresh_expires_in=int(data.get("refresh_expires_in", 0) or 0),
            session_state=str(data.get("session_state", "")),
            scope=str(data.get("scope", "")),
            domain=str(data.get("domain", "")),
            last_refresh_time=float(data.get("last_refresh_time", 0.0) or 0.0),
            expires_at=float(data.get("expires_at", 0.0) or 0.0),
            refresh_expires_at=float(data.get("refresh_expires_at", 0.0) or 0.0),
        )


# ── 账号 ────────────────────────────────────────────────────────────────
def identity_key(uid: str, account_type: str, enterprise_id: str) -> str:
    """身份三元组 → 稳定的本地目录名。

    用哈希而不是拼接：``uid`` 里可能有 ``@`` / ``:``，直接拼成目录名在
    Windows 上是非法路径，而且企业 id 参与后长度不可控。
    """
    seed = f"{uid}\x1f{account_type}\x1f{enterprise_id}".encode("utf-8")
    return hashlib.sha256(seed).hexdigest()[:16]


@dataclass(frozen=True)
class AuthAccount:
    """服务端账号档案里本项目真正用得到的那些字段。"""

    uid: str
    nickname: str = ""
    account_type: str = "personal"
    enterprise_id: str = ""
    enterprise_name: str = ""
    idp: str = ""
    department_full_name: str = ""
    oneid_account_id: str = ""
    plugin_enabled: bool = True
    phone: str = ""
    avatar_url: str = ""
    raw: dict = field(default_factory=dict, compare=False, repr=False)
    email: str = ""
    username: str = ""

    # ── 派生 ────────────────────────────────────────────────────────────
    @property
    def identity(self) -> tuple[str, str, str]:
        return (self.uid, self.account_type, self.enterprise_id)

    @property
    def id(self) -> str:
        """本地数据目录名，也是账号表里的一行。"""
        return identity_key(*self.identity)

    @property
    def is_enterprise(self) -> bool:
        return self.account_type == "enterprise" or bool(self.enterprise_id)

    @property
    def display_name(self) -> str:
        return self.nickname or self.email or self.phone or self.uid

    @property
    def subtitle(self) -> str:
        """面板副标题：企业身份优先说企业，个人版说号段。"""
        if self.is_enterprise:
            return self.enterprise_name or self.department_full_name or "企业版"
        return self.email or (masked_phone(self.phone) if self.phone else "个人版")

    # ── 序列化 ──────────────────────────────────────────────────────────
    def to_dict(self) -> dict:
        return {
            "uid": self.uid, "nickname": self.nickname, "account_type": self.account_type,
            "enterprise_id": self.enterprise_id, "enterprise_name": self.enterprise_name,
            "idp": self.idp, "department_full_name": self.department_full_name,
            "oneid_account_id": self.oneid_account_id, "plugin_enabled": self.plugin_enabled,
            "phone": self.phone, "avatar_url": self.avatar_url, "email": self.email,
            "username": self.username,
        }

    @classmethod
    def from_payload(cls, data: dict) -> "AuthAccount":
        """服务端档案 → 本模型。字段名容错规则同 :class:`AuthTokens`。"""
        data = data or {}
        enterprise_id = str(_pick(data, "enterprise_id", "enterpriseId") or "")
        account_type = str(_pick(data, "account_type", "accountType", "type",
                                 default="enterprise" if enterprise_id else "personal") or "")
        return cls(
            uid=str(_pick(data, "uid", "user_id", "userId") or ""),
            nickname=str(_pick(data, "nickname", "userNickname") or ""),
            account_type=account_type or "personal",
            enterprise_id=enterprise_id,
            enterprise_name=str(_pick(data, "enterprise_name", "enterpriseName") or ""),
            idp=str(_pick(data, "idp") or ""),
            department_full_name=str(_pick(data, "department_full_name", "departmentFullName") or ""),
            oneid_account_id=str(_pick(data, "oneid_account_id", "oneidAccountId") or ""),
            plugin_enabled=bool(_pick(data, "plugin_enabled", "pluginEnabled", default=True)),
            phone=str(_pick(data, "phone", "phoneNumber") or ""),
            avatar_url=str(_pick(data, "avatar_url", "avatarUrl") or ""),
            email=str(_pick(data, "email", "emailAddress") or ""),
            username=str(_pick(data, "username") or ""),
            raw=data,
        )

    @classmethod
    def from_dict(cls, data: dict) -> "AuthAccount":
        return cls.from_payload(data)


def masked_phone(phone: str) -> str:
    """中间四位打码。手机号可能来自服务端档案，也可能是空。"""
    phone = str(phone or "")
    return f"{phone[:3]}****{phone[-4:]}" if len(phone) == 11 else phone


def _dedupe(accounts: Iterable[AuthAccount]) -> list[AuthAccount]:
    """按身份三元组去重且保序：同一身份在 ``accounts`` 与 ``allAccounts`` 里
    各出现一次是正常的，合并时不能变成两条。"""
    seen: set[tuple[str, str, str]] = set()
    result: list[AuthAccount] = []
    for account in accounts:
        if account.identity in seen:
            continue
        seen.add(account.identity)
        result.append(account)
    return result


# ── 会话 ────────────────────────────────────────────────────────────────
@dataclass
class AuthSession:
    """一份完整登录态：当前身份 + 凭证 + 该身份可切换的全部账号。"""

    account: AuthAccount
    auth: AuthTokens
    accounts: list[AuthAccount] = field(default_factory=list)
    all_accounts: list[AuthAccount] = field(default_factory=list)
    logged_in_at: float = 0.0

    def __post_init__(self):
        if not self.logged_in_at:
            self.logged_in_at = time.time()
        self.accounts = _dedupe(self.accounts or self.all_accounts or [self.account])
        self.all_accounts = _dedupe(self.all_accounts or self.accounts)

    # ── 判定与不变量 ────────────────────────────────────────────────────
    def usable(self) -> bool:
        return self.auth.has_usable_token()

    def authority_key(self) -> str:
        """身份上下文指纹。

        刷新前后必须一致；不一致说明服务端把会话换成了另一个人（或另一家企业），
        此时**不能**把新令牌安静地写进旧身份的目录里——那等于把 A 的本地信任
        决定交给 B。``domain`` 也进来：换环境同样是一次身份变更。
        """
        parts = (self.account.uid, self.account.account_type, self.account.enterprise_id,
                 self.account.oneid_account_id, self.account.department_full_name,
                 self.account.idp, self.auth.token_type, self.auth.domain)
        return "\x1f".join(str(item) for item in parts)

    def switching_to(self, account: AuthAccount, tokens: AuthTokens) -> "AuthSession":
        return AuthSession(account=account, auth=tokens, accounts=self.accounts,
                           all_accounts=self.all_accounts, logged_in_at=self.logged_in_at)

    def with_tokens(self, tokens: AuthTokens) -> "AuthSession":
        return AuthSession(account=self.account, auth=tokens, accounts=self.accounts,
                           all_accounts=self.all_accounts, logged_in_at=self.logged_in_at)

    def describe(self) -> str:
        label = masked_phone(self.account.phone) if self.account.phone else self.account.uid
        return f"{label} · {self.account.subtitle}"

    # ── 序列化 ──────────────────────────────────────────────────────────
    def to_dict(self) -> dict:
        return {
            "logged_in_at": self.logged_in_at,
            "account": self.account.to_dict(),
            "auth": self.auth.to_dict(),
            "accounts": [item.to_dict() for item in self.accounts],
            "all_accounts": [item.to_dict() for item in self.all_accounts],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AuthSession":
        data = data or {}
        account = AuthAccount.from_dict(data.get("account") or {})
        tokens = AuthTokens.from_dict(data.get("auth") or {})
        accounts = [AuthAccount.from_dict(item) for item in data.get("accounts") or []
                    if isinstance(item, dict)]
        all_accounts = [AuthAccount.from_dict(item) for item in data.get("all_accounts") or []
                        if isinstance(item, dict)]
        return cls(account=account, auth=tokens, accounts=accounts, all_accounts=all_accounts,
                   logged_in_at=float(data.get("logged_in_at", 0.0) or 0.0))


def merge_accounts(session: AuthSession, accounts: list[AuthAccount],
                   all_accounts: list[AuthAccount] | None = None) -> AuthSession:
    """把 ``/accounts`` 的响应合并回会话，顺手把当前账号的档案换新。

    当前账号在 ``allAccounts`` 里回填详情这一步是必要的：``/login/account`` 返回的
    是「令牌绑定的那个身份」，字段比账号列表少（可能没有昵称/企业名）。
    """
    every = _dedupe(all_accounts or accounts)
    current = next((item for item in every if item.identity == session.account.identity),
                   session.account)
    return AuthSession(account=current, auth=session.auth, accounts=_dedupe(accounts),
                       all_accounts=every, logged_in_at=session.logged_in_at)
