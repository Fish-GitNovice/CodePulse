import asyncio

import pytest

from codepulse.command import Command, Kind, Registry, parse, register_builtins
from codepulse.prompt import EXECUTE_DIRECTIVE
from codepulse.tui.commands import dispatch_slash, new_command_registry
from codepulse.tui.complete import CompletionMenu, MAX_ROWS


async def noop(ui, arguments=""):
    pass


def command(name, aliases=(), hidden=False):
    return Command(name, "description", Kind.LOCAL, noop, aliases, hidden)


@pytest.mark.parametrize("conflict", [command("FIRST"), command("second", ("first",)), command("alias")])
def test_registry_conflicts_are_atomic_and_case_insensitive(conflict):
    reg = Registry()
    reg.register(command("first", ("alias",)))
    with pytest.raises(RuntimeError, match="first|alias"):
        reg.register(conflict)
    assert reg.lookup("FIRST").name == "first"
    assert reg.lookup("second") is None
    assert len(reg.visible()) == 1


def test_collision_inside_one_registration_and_hidden_rules():
    reg = Registry()
    with pytest.raises(RuntimeError, match="dup"):
        reg.register(command("dup", ("DUP",)))
    reg.register(command("zebra", ("animal",)))
    reg.register(command("alpha"))
    reg.register(command("secret", hidden=True))
    assert [cmd.name for cmd in reg.visible()] == ["alpha", "zebra"]
    assert reg.lookup("secret") is not None
    assert not reg.prefix_match("/animal")
    assert [cmd.name for cmd in reg.prefix_match("/Z")] == ["zebra"]
    assert "secret" not in reg.help_text()


@pytest.mark.parametrize("text,expected", [
    ("", ("", "", False)), ("  ", ("", "", False)), ("hello", ("", "", False)),
    ("  /Help \t ", ("help", "", True)), ("/", ("", "", True)),
    ('/MCP\tadd test "a b"', ("mcp", 'add test "a b"', True)),
    ("/review\nextra", ("review", "extra", True)),
    ("/ review", ("", "review", True)),
])
def test_parse_preserves_raw_argument_tail(text, expected):
    assert parse(text) == expected


class RecordingUI:
    def __init__(self, idle=True):
        self.messages, self.errors, self.injected, self.actions = [], [], [], []
        self.current_mode = "plan"
        self.is_idle = idle
        # 信任门：项目级 Skill 在确认前只以「待确认」形态出现在 /skill 里。
        self.pending = []

    def println(self, message): self.messages.append(message)
    def error(self, message): self.errors.append(message)
    def mode(self): return self.current_mode
    def set_mode(self, mode): self.current_mode = mode
    def inject_and_send(self, label, prompt): self.injected.append((label, prompt))
    def usage_in(self): return 120
    def usage_out(self): return 45
    def model_name(self): return "offline"
    def cwd(self): return "work"
    def tool_count(self): return 4
    def memory_files(self): return ["项目：MEMORY.md", "用户：pref.md"]
    def session_path(self): return "work/conversation.jsonl"
    def session_id(self): return "session"
    def idle(self): return self.is_idle
    def quit(self): self.actions.append("exit")
    def force_compact(self): self.actions.append("compact")
    def open_resume_menu(self): self.actions.append("resume")
    def clear_and_new_session(self): self.actions.append("clear")
    def extension(self, name, arguments): self.actions.append((name, arguments))
    def list_catalog_skills(self): return []
    def list_active_skills(self): return []
    def pending_skills(self): return list(self.pending)

    def allow_skill(self, name):
        skill = next((item for item in self.pending if item.meta.name == name), None)
        if skill is None:
            return None
        self.pending.remove(skill)
        return "将把正文注入对话（激活后生效）"

    def hook_summaries(self): return []
    def hook_sources(self): return []
    # 信任门：项目级 shell / http hooks 在确认前不进引擎（hook/trust.py）。
    def pending_hook_rules(self): return []
    def allow_hook(self, name): return None
    def list_agents(self): return []
    def task_summaries(self): return []
    async def cancel_task(self, task_id): return False
    def worktree_accessor(self): return self._worktree

    _worktree = None


class PendingSkill:
    """最小待确认 Skill 桩：/skill 只读 meta 与 tool_specs。"""

    def __init__(self, name, description="来自项目配置", mode="inline", tool_specs=()):
        self.meta = PendingSkillMeta(name, description, mode)
        self.tool_specs = list(tool_specs)


class PendingSkillMeta:
    def __init__(self, name, description, mode):
        self.name, self.description, self.mode = name, description, mode

    def is_fork(self):
        return self.mode == "fork"


class StubWorktreeAccessor:
    """最小 Worktree 访问器：只实现命令层会用到的几个方法。"""

    def __init__(self):
        self.calls = []
        self.items = []

    async def create(self, name):
        self.calls.append(("create", name))
        return f"/repo/.codepulse/worktrees/{name}", f"worktree-{name}"

    def list(self):
        return self.items

    async def enter(self, name):
        self.calls.append(("enter", name))

    async def exit(self, action, discard):
        self.calls.append(("exit", action, discard))
        return action == "remove"

    async def remove(self, name, discard):
        self.calls.append(("remove", name, discard))


def test_builtins_and_handlers_using_only_ui_protocol():
    async def check():
        reg = Registry()
        register_builtins(reg)
        assert len(reg.visible()) == 20
        assert reg.lookup('continue') is not None
        assert {cmd.kind for cmd in reg.visible()} == set(Kind)
        ui = RecordingUI()
        await reg.lookup("help").handler(ui, "")
        assert ui.messages[-1].splitlines() == reg.help_text().splitlines()
        await reg.lookup("status").handler(ui, "")
        assert [line.split(":")[0].strip() for line in ui.messages[-1].splitlines()] == ["Mode", "Tokens", "Tools", "Memories", "Model", "Directory"]
        # /review 不是内置命令（由 review Skill 接管），/skill 顶替入列；
        # 另有 /hooks、/agents、/tasks、/task、/worktree、/teams。
        for name in ("memory", "permission", "session", "plan", "do", "skill", "hooks", "agents", "tasks", "compact", "resume", "clear", "exit"):
            await reg.lookup(name).handler(ui, "")
        assert ui.current_mode == "default"
        assert ui.injected == [("/do", EXECUTE_DIRECTIVE)]
        assert ui.actions == ["compact", "resume", "clear", "exit"]
        assert ui.messages[-4:] == [
            "No skills loaded.",
            "No hooks loaded.",
            "No subagents loaded.",
            "No background tasks.",
        ]

        # /worktree：没有参数给用法，没有访问器给降级提示，有访问器则正常输出
        await reg.lookup("worktree").handler(ui, "")
        assert "用法" in ui.errors[-1]
        await reg.lookup("worktree").handler(ui, "list")
        assert "Worktree 功能未启用" in ui.errors[-1]
        ui._worktree = StubWorktreeAccessor()
        await reg.lookup("worktree").handler(ui, "list")
        assert ui.messages[-1] == "当前没有 Worktree。"
        await reg.lookup("worktree").handler(ui, "create alice")
        assert ui.messages[-1].startswith("Worktree 已创建：") and "worktree-alice" in ui.messages[-1]
        await reg.lookup("worktree").handler(ui, "remove alice --discard")
        assert ui._worktree.calls == [("create", "alice"), ("remove", "alice", True)]
        assert reg.lookup("team") is reg.lookup("teams")
        await reg.lookup("team").handler(ui, "")
        assert ui.actions[-1] == ("teams", "")
    asyncio.run(check())


def test_skill_trust_gate_lists_pending_then_confirms_by_name():
    """项目级 Skill 在 `/skill allow` 之前只做展示，不混进可用目录。"""

    async def check():
        reg = Registry()
        register_builtins(reg)
        ui = RecordingUI()
        ui.pending = [PendingSkill("deploy", "部署到预发环境")]
        await reg.lookup("skill").handler(ui, "")
        assert ui.messages[0] == "未确认（来自项目配置，已停用）："
        assert ui.messages[1].startswith("  /deploy") and "部署到预发环境" in ui.messages[1]
        assert "将把正文注入对话" in ui.messages[2]
        assert ui.messages[-1] == "确认执行：/skill allow <名称>"

        await reg.lookup("skill").handler(ui, "deploy")
        assert ui.errors[-1] == "用法：/skill [allow <名称>]"

        await reg.lookup("skill").handler(ui, "allow deploy")
        assert ui.messages[-1] == "已确认并激活 Skill「deploy」。将把正文注入对话（激活后生效）"
        assert ui.pending == []

        await reg.lookup("skill").handler(ui, "allow deploy")
        assert ui.errors[-1] == "没有待确认的 Skill「deploy」。"

        await reg.lookup("skill").handler(ui, "")
        assert ui.messages[-1] == "No skills loaded."
    asyncio.run(check())


def test_dispatch_busy_queries_allowed_mutations_and_prompts_rejected():
    async def check():
        reg, ui = new_command_registry(), RecordingUI(idle=False)
        for text in ("/Help", "/status", "/memory", "/permission", "/session"):
            assert await dispatch_slash(text, reg, ui)
        assert len(ui.messages) == 5
        for text in ("/clear", "/settings", "/do", "/plan", "/resume", "/permission mode default", "/memory clear", "/mcp add x y"):
            assert await dispatch_slash(text, reg, ui)
        assert len(ui.errors) == 8 and all("请等待" in text for text in ui.errors)
        assert not ui.actions and not ui.injected and ui.current_mode == "plan"
        assert not await dispatch_slash("ordinary message", reg, ui)
        await dispatch_slash("/foobar", reg, ui)
        assert "/help" in ui.errors[-1]
        ui.is_idle = True
        await dispatch_slash("/session unwanted", reg, ui)
        assert not ui.injected
        await dispatch_slash("/?", reg, ui)
        assert len(ui.messages) == 6
    asyncio.run(check())


def test_handler_failure_is_visible_and_not_a_model_message():
    async def broken(ui, arguments):
        raise ValueError("failure")
    async def check():
        reg, ui = Registry(), RecordingUI()
        reg.register(Command("broken", "broken", Kind.LOCAL, broken))
        assert await dispatch_slash("/broken", reg, ui)
        assert "failure" in ui.errors[-1] and not ui.injected
    asyncio.run(check())


def test_completion_scrolling_filtering_and_boundaries():
    reg = new_command_registry()
    menu = CompletionMenu()
    menu.update("/", reg)
    # 终端版命令 = 20 个内置（含 continue）+ 七个终端入口（含 /doctor）。
    assert menu.active and len(menu.items) == 27
    for _ in range(12): menu.move(1)
    assert menu.offset > 0
    assert len(menu.render(60).plain.splitlines()) <= MAX_ROWS
    assert "/" + menu.selected().name in menu.render(60).plain
    menu.update("/s", reg)
    assert [cmd.name for cmd in menu.items] == ["schedules", "session", "settings", "skill", "status"]
    menu.update("/config", reg)
    assert menu.active and menu.selected() is None
    assert "无匹配" in menu.render(60).plain
    for text in ("", "normal", "/help\n", "/memory clear", "/help "):
        menu.update(text, reg)
        assert not menu.active
    # 大小写与别名归一化由 registry 索引负责。原来还有一个 normalize_command
    # 包装层，但它没有任何生产调用者（dispatch_slash 才是真实入口），已删除；
    # 这里改成直接断言真实索引，避免再给死代码养一条测试。
    assert reg.lookup(parse("/Help")[0]).name == "help"
    assert reg.lookup(parse("/history")[0]).name == "resume"


def test_tui_and_desktop_share_one_command_dispatcher():
    from codepulse.command import dispatch
    from codepulse.desktop.chat.desktop_commands import dispatch as desktop_dispatch

    assert dispatch_slash is dispatch
    assert desktop_dispatch is dispatch
