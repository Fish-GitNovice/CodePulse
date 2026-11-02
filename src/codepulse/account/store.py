"""账号层门面：会话存储、身份目录隔离、按账号分离的用户态。

两个位置分工明确，别混：

* ``~/.codepulse/account/`` —— 账号层自己的东西：``auth/<id>.info``（加密会话）、
  ``keyblob`` + ``protector.bin``（密钥环）、``auth.json``（端点配置）。
  **必须留在根目录**：它决定了「这次该读哪套数据目录」，跟着账号搬进去就再也
  读不到了。
* ``~/.codepulse/users/<身份>/`` —— 该身份的全部用户态（桌面设置、会话、权限
  配置…）。:func:`activate` 把 ``CODEPULSE_HOME`` 指过去之后，`userdirs.home()`
  自然落到身份目录里，其余代码一行都不用改。

身份目录名是 ``uid + 账号类型 + 企业 id`` 的哈希（见 ``session.identity_key``）。
同一个人在不同企业下是**两个目录**：把企业 A 的信任决定留给企业 B，是这类隔离里
最不该出的一种串号。
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Callable

from .. import userdirs
from .manager import AuthManager
from .protocol import AuthConfig, ExternalLinkAuthProvider, load_device_nonce
from .session import AuthAccount, AuthSession, masked_phone
from .storage import FileSessionStorage

# 登录成功后可以整块搬进账号目录的本机数据。`cache`/`logs`/`runtimes` 是可重建的
# 中间产物，搬过去只会在每个账号下复制一份垃圾，直接留在根目录。
MIGRATED_ITEMS = ("desktop.ini", "config.yaml", "config_trust.yaml", "mcp_trust.yaml",
                  "chats", "desktop-backgrounds", "fonts", "automation")
# 根目录里永远不属于某个账号的东西。
ROOT_ONLY = frozenset({"account", "users", "cache", "logs", "runtimes"})


class AccountStore:
    """账号层的唯一入口。界面只跟它和 :class:`AuthManager` 打交道。

    ``root`` 显式传入时不读环境变量——测试和「切换账号」流程都必须在
    ``CODEPULSE_HOME`` 已经被改掉之后，仍然指向真正的根目录。
    """

    def __init__(self, root=None, *, clock=None, provider: ExternalLinkAuthProvider | None = None):
        self.root = Path(root).expanduser() if root is not None else userdirs.home()
        self.config_dir = self.root / "account"
        self.storage = FileSessionStorage(self.config_dir, clock=clock or time.time)
        self._clock = clock or time.time
        self._provider = provider
        self._manager: AuthManager | None = None

    # ── 认证 ────────────────────────────────────────────────────────────
    @property
    def auth(self) -> AuthManager:
        """懒建 :class:`AuthManager`。

        懒建不只是省时间：构建它要读端点配置、按需初始化密钥环（Windows 上等于
        敲一次 DPAPI），而「只是想看看有没有登录」这种调用不该付出这个代价。
        """
        if self._manager is None:
            config = AuthConfig.load(self.config_dir)
            provider = self._provider or ExternalLinkAuthProvider(config)
            self._manager = AuthManager(self.storage, provider, clock=self._clock)
        return self._manager

    def device_nonce(self) -> str:
        return load_device_nonce(self.config_dir)

    def session(self) -> AuthSession | None:
        return self.auth.session()

    def current(self) -> AuthAccount | None:
        """当前登录的身份；未登录返回 ``None``。"""
        session = self.session()
        return session.account if session is not None else None

    def accounts(self) -> list[AuthAccount]:
        """当前身份能切换到的全部账号（含未启用插件的）。"""
        session = self.session()
        return list(session.all_accounts) if session is not None else []

    def find(self, uid: str) -> AuthAccount | None:
        return next((item for item in self.accounts() if item.uid == uid), None)

    def sign_out(self) -> None:
        self.auth.logout()

    def encryption_label(self) -> str:
        return self.storage.encryption_label()

    def watch(self, callback: Callable[[], None]):
        """监听会话文件的外部变化（另一个进程登录/登出）。返回可 ``stop()`` 的句柄。"""
        return self.storage.watcher(callback).start()

    def close(self) -> None:
        if self._manager is not None:
            self._manager.close()

    # ── 数据目录 ────────────────────────────────────────────────────────
    def home_for(self, account: AuthAccount) -> Path:
        return self.root / "users" / account.id


def account_home(account: AuthAccount, *, root=None) -> Path:
    base = Path(root).expanduser() if root is not None else userdirs.home()
    return base / "users" / account.id


def activate(account: AuthAccount, *, root=None) -> Path:
    """把用户态目录切到该身份，返回身份目录。

    第一次为某个身份激活时，顺手把"没有账号时代"的本机数据整体搬进来：那批数据
    本来就是这个人的，搬过去才能接着用；同卷 rename，91 MB 的会话目录也是瞬时的。
    """
    base = Path(root).expanduser() if root is not None else userdirs.home()
    target = account_home(account, root=base)
    fresh = not target.exists()
    target.mkdir(parents=True, exist_ok=True)
    if fresh:
        migrate_legacy(base, target)
    seed_model_config(target, base)
    os.environ[userdirs.ENV_HOME] = str(target)
    refresh_default_paths()
    return target


def seed_model_config(target: Path, root: Path) -> Path | None:
    """新身份目录里补一份模型配置。

    ``config.yaml`` 是这台机器上**这个人**的模型清单与密钥，不是某个身份的私有
    偏好；而桌面端一份都找不到时会直接以「配置错误」退出。所以新身份第一次启动
    时从根目录、或已有身份里（取最新的一份）复制过来，让新身份进得去——要区分
    身份自己的模型，用户在设置里改就行。
    """
    destination = target / "config.yaml"
    if destination.exists():
        return None
    candidates = [root / "config.yaml"]
    users = root / "users"
    if users.is_dir():
        try:
            found = sorted(users.glob("*/config.yaml"), key=lambda item: item.stat().st_mtime,
                           reverse=True)
        except OSError:
            found = []
        candidates += found
    for source in candidates:
        try:
            if source.is_file():
                shutil.copy2(source, destination)
                return destination
        except OSError:
            continue
    return None


def deactivate(root=None) -> None:
    """退回根目录（退出登录时用）。

    给了 ``root`` 就把 ``CODEPULSE_HOME`` 显式指回去，而不是直接 pop：测试和
    自定义 ``CODEPULSE_HOME`` 的部署里，"根目录"并不等于默认的 ``~/.codepulse``，
    pop 掉会跑到开发机的真实目录上去。
    """
    if root is None:
        os.environ.pop(userdirs.ENV_HOME, None)
    else:
        os.environ[userdirs.ENV_HOME] = str(Path(root).expanduser())
    refresh_default_paths()


def seed_guest_config(root=None) -> Path | None:
    """未登录启动时根目录缺 ``config.yaml``：从任一身份目录借一份回来。

    和 :func:`seed_model_config` 是一对镜像。登录会把根目录的数据整体搬进身份
    目录（见 :func:`migrate_legacy`），于是"先登录、再退出登录"之后根目录是空的；
    而桌面端一份模型配置都找不到时会直接以「配置错误」退出——游客身份不该因此
    连界面都进不去。
    """
    base = Path(root).expanduser() if root is not None else userdirs.home()
    return seed_model_config(base, base)


# 用户级信任库的位置是**导入期**算成的模块常量（`hook/trust.py` 等四处的
# `DEFAULT_TRUST_PATH`）。进程里切账号目录不会重跑导入，这些常量就还指着上一个
# 身份——等于把 A 账号的信任决定交给 B 账号，是这类隔离里最不该出的一种串号。
# 所以目录一动就按新的 `CODEPULSE_HOME` 重算一遍（各模块取用时读的是模块属性，
# 重算即生效，不需要重启进程）。
_PATH_CONSTANTS = {
    "hook.trust": "hook_trust.yaml",
    "mcp.trust": "mcp_trust.yaml",
    "permission.trust": "permission_trust.yaml",
    "skills.trust": "skill_trust.yaml",
}


def refresh_default_paths() -> list[Path]:
    """按当前 ``CODEPULSE_HOME`` 重算各信任库默认路径，返回刷新过的路径。

    只刷已经导入的模块：还没导入的模块下次导入时自然读到新的目录。
    """
    import sys

    package = __package__.rpartition(".")[0] or __package__
    updated: list[Path] = []
    for suffix, filename in _PATH_CONSTANTS.items():
        module = sys.modules.get(f"{package}.{suffix}")
        if module is None:
            continue
        target = userdirs.path(filename)
        module.DEFAULT_TRUST_PATH = target
        updated.append(target)
    return updated


def migrate_legacy(root: Path, target: Path) -> list[str]:
    """把根目录下的本机数据搬进身份目录，返回搬走的条目名。

    只搬 :data:`MIGRATED_ITEMS` 里列出的那些——``cache``/``logs`` 这类中间产物
    跟着身份走没有任何意义。任何一项失败都只跳过：登录本身不该因为搬家失败而中断。
    """
    moved: list[str] = []
    for name in MIGRATED_ITEMS:
        source = root / name
        if not source.exists() or (target / name).exists():
            continue
        if name in ROOT_ONLY:
            continue
        try:
            shutil.move(str(source), str(target / name))
            moved.append(name)
        except (OSError, shutil.Error):
            continue
    return moved


def describe(account: AuthAccount | None) -> str:
    """状态栏/日志用的一句话。"""
    if account is None:
        return "未登录"
    label = masked_phone(account.phone) if account.phone else account.uid
    return f"已登录 {label}"


def signed_in_at(store: AccountStore) -> str:
    from datetime import datetime

    session = store.session()
    if session is None or not session.logged_in_at:
        return ""
    return datetime.fromtimestamp(session.logged_in_at).strftime("%Y-%m-%d %H:%M")
