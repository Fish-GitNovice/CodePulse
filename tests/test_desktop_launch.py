"""启动时"这次跑在哪个目录"这一步。

登录不再是启动门禁：没有账号照样进客户端，数据落在根目录；侧栏账号面板里点
「登录」再归到账号名下。这一层只负责在**导入界面层之前**把 `CODEPULSE_HOME`
定下来（信任库路径是导入期常量），所以单独测它，不构造真实窗口。
"""

import pytest

from codepulse import userdirs
from codepulse.account import AccountStore, AuthAccount, AuthSession, AuthTokens
from codepulse.desktop.shell.desktop_launch import startup_account


@pytest.fixture
def store(tmp_path):
    instance = AccountStore(tmp_path / "home")
    yield instance
    instance.close()


def sign_in(store, uid="u-1", enterprise_id=""):
    """直接写一份会话：等价于「服务端已经登录成功」。"""
    account = AuthAccount(uid=uid, nickname="演示账号", phone="13800001234",
                          enterprise_id=enterprise_id,
                          account_type="enterprise" if enterprise_id else "personal")
    store.storage.save(AuthSession(
        account=account,
        auth=AuthTokens(access_token="A" * 40, refresh_token="R" * 40, expires_in=3600,
                        domain="127.0.0.1"),
        accounts=[account], all_accounts=[account]))
    store.auth.restore()
    return account


def test_without_a_session_the_app_starts_as_a_guest_in_the_root_directory(store):
    assert startup_account(store) is None
    # 游客数据就落在根目录——它本来就是账号层出现之前的那套用户态目录。
    assert userdirs.home() == store.root


def test_a_valid_session_switches_the_directory_before_the_window_is_built(store):
    account = sign_in(store)
    started = startup_account(store)
    assert started is not None and started.id == account.id
    assert userdirs.home() == store.home_for(account)


def test_guest_start_reclaims_a_model_config_after_a_previous_sign_out(store):
    """先登录（数据整体搬进账号目录）再退出：根目录不能是空的。

    桌面端一份模型配置都找不到时会直接以「配置错误」退出——游客身份不该连
    界面都进不去。
    """
    account = sign_in(store)
    home = store.home_for(account)
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("providers: []\n", encoding="utf-8")
    store.sign_out()
    assert store.current() is None            # 登出标记生效，走游客分支

    assert startup_account(store) is None      # 会话被清掉之后走游客分支
    assert (store.root / "config.yaml").read_text(encoding="utf-8") == "providers: []\n"


def test_startup_does_not_block_on_login(store, monkeypatch):
    """启动路径里不许再出现"弹登录窗"这种阻塞动作。"""
    from codepulse.desktop.settings import desktop_login

    def unexpected(*_args, **_kwargs):
        raise AssertionError("启动时不该弹登录窗：未登录也能进客户端")

    monkeypatch.setattr(desktop_login.BrowserLogin, "start", unexpected)
    assert startup_account(store) is None
