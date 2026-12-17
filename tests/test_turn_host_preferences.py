"""会话 worker 必须拿到偏好快照：TurnRunner 里读偏好不该抛 AttributeError。

回归的是「发送消息 1 秒后失败，原始信息 AttributeError: 'SessionTurn' object
has no attribute 'preferences'」——`TurnRunner._run_turn` 直接读了
`self.preferences.auto_memory_enabled`，而桌面轮次跑在 `SessionTurn` 快照上，
快照当时没有拷 `preferences`。
"""
from codepulse.desktop.chat.desktop_runs import SessionTurn
from codepulse.desktop.shell.desktop_loop import _read_host_options
from codepulse.preferences import Preferences


class _FakeWindow:
    """SessionTurn 会把宿主类型的这几个方法绑回 worker，所以得真在类型上。"""

    def __init__(self, preferences=None):
        self.session_controller = type("_Controller", (), {"project": "P"})()
        self.messages = object()
        if preferences is not None:
            self.preferences = preferences
            self.reply_review_enabled = preferences.reply_review_enabled
            self.custom_instructions = preferences.custom_instructions
            self.auto_checkpoints_enabled = preferences.auto_checkpoints_enabled

    def worker_loop(self):
        return None

    def _model_config_path(self):
        return None

    def register_extra_tools(self):
        pass

    def _subagent_host(self):
        pass

    def effective_cwd(self):
        pass

    def _skill_system_prompt(self):
        pass

    def team_tool_filter(self):
        pass


def test_session_turn_snapshots_preferences_switches():
    preferences = Preferences(
        auto_memory_enabled=False,
        reply_review_enabled=False,
        auto_checkpoints_enabled=False,
        custom_instructions="只用中文回答",
    )
    runner = SessionTurn(_FakeWindow(preferences))

    assert runner.preferences is preferences
    options = _read_host_options(runner)
    assert options.auto_memory_enabled is False
    assert options.reply_review_enabled is False
    assert options.auto_checkpoints_enabled is False
    assert options.custom_instructions == "只用中文回答"


def test_host_without_preferences_still_yields_defaults():
    """嵌入方的最小 worker 没有 preferences：读选项要落默认值，而不是抛异常。"""
    options = _read_host_options(SessionTurn(_FakeWindow()))

    assert options.auto_memory_enabled is True
    assert options.reply_review_enabled is True
    assert options.custom_instructions == ""
