import asyncio
import io
import json
import zipfile
from pathlib import Path

import pytest

from codepulse.command import Command, Registry, SkillSummary
from codepulse.command.skills import register_skills_as_commands
from codepulse.skills import (
    ActiveSkills,
    Catalog,
    SkillSource,
    parse_frontmatter_and_body,
    parse_skill_dir,
    parse_tool_json,
    render_body,
)
from codepulse.skills.install import _download, _extract, _validate_entries, _zip_links
from codepulse.skills.types import Skill, SkillMeta, ToolSpec
from codepulse.tool.skill_tool import SkillTool
from codepulse.command import Kind
from codepulse.config import ProviderConfig
from codepulse.llm import StreamEnd, TextDelta
from codepulse.tool import new_default_registry
from codepulse.tui.app import InputArea, CodePulseApp
from codepulse.tui.transcript import Transcript
from codepulse.permission import PermissionEngine


def write_skill(root: Path, name="demo", description="demo description", body="body", **frontmatter):
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    values = {"name": name, "description": description, **frontmatter}
    lines = ["---", *[f"{key}: {json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value}" for key, value in values.items()], "---", "", body]
    (directory / "SKILL.md").write_text("\n".join(lines), encoding="utf-8")
    return directory


def test_parser_supports_required_shape_aliases_and_rejects_missing_file(tmp_path):
    directory = write_skill(tmp_path, allowedTools=["read"], context="recent", mode="fork")
    (directory / "tool.json").write_text(json.dumps({"tools": [{
        "name": "inspect", "description": "inspect", "input_schema": {"type": "object"}, "command": ["python", "inspect.py"]
    }]}), encoding="utf-8")
    skill = parse_skill_dir(directory, SkillSource.PROJECT)
    assert skill.meta.allowed_tools == ["read"]
    assert skill.meta.fork_context == "recent" and skill.meta.is_fork()
    assert skill.tool_specs[0].base_dir == directory.resolve()
    assert skill.source is SkillSource.PROJECT
    with pytest.raises(FileNotFoundError):
        parse_skill_dir(tmp_path / "missing", SkillSource.PROJECT)
    spec = parse_tool_json(b'{"tools": [{"name":"x","command":["python","x.py"]}]}', base_dir=tmp_path)
    assert spec[0].base_dir == tmp_path


def test_parser_invalid_mode_falls_back_and_frontmatter_is_strict(capsys):
    meta, body = parse_frontmatter_and_body("---\nname: x\ndescription: y\nmode: weird\n---\nhello")
    assert meta.mode == "inline" and body == "hello"
    assert "未知 mode" in capsys.readouterr().err
    with pytest.raises(ValueError):
        parse_frontmatter_and_body("name: x")


def test_catalog_builtin_and_project_user_precedence(tmp_path):
    user = tmp_path / "user-skills"
    work = tmp_path / "work"
    write_skill(user, "commit", "user commit")
    write_skill(user, "custom", "user custom")
    write_skill(work / ".codepulse" / "skills", "commit", "project commit")
    write_skill(work / ".codepulse" / "skills", "custom", "custom skill")
    catalog = Catalog.load(work, user_dir=user, allow_untrusted=True)
    assert catalog.names() == ["commit", "custom", "documents", "frontend", "game-2d", "graphics", "homework", "person", "research", "review", "spreadsheets", "test", "writing"]
    assert catalog.get("commit").source is SkillSource.BUILTIN
    assert catalog.get("custom").meta.description == "custom skill"
    catalog.reload(work, user_dir=user, allow_untrusted=True)
    assert catalog.get("custom") is not None


def test_catalog_validation_and_prompt_adapters(tmp_path):
    catalog = Catalog()
    skill = Skill(SkillMeta("demo", "demo", allowed_tools=["missing"]), "body", str(tmp_path), SkillSource.PROJECT)
    catalog.register(skill)
    class Tools:
        def get(self, name): return None
    issues = catalog.validate_tools(Tools())
    assert [(x.skill_name, x.tool_name) for x in issues] == [("demo", "missing")]
    active = ActiveSkills()
    active.activate("demo", "body")
    active.activate("demo", "updated")
    assert active.names() == ["demo"]
    assert active.snapshot()[-1].body == "updated"
    active.clear()
    assert active.snapshot() == []


def test_deactivating_one_skill_keeps_the_others_addressable():
    """停用中间一条之后，剩下的条目仍按新下标更新正文。

    只 `del` 不重建下标表，下一次「重复激活同名」会写到别人的位置上（或直接
    越界），表现为两个 Skill 的正文互相串。
    """
    active = ActiveSkills()
    for name in ("alpha", "beta", "gamma"):
        active.activate(name, f"{name} body")

    assert active.deactivate("beta") is True
    assert active.names() == ["alpha", "gamma"]
    assert active.deactivate("beta") is False

    active.activate("gamma", "gamma updated")
    assert active.names() == ["alpha", "gamma"]
    assert [entry.body for entry in active.snapshot()] == ["alpha body", "gamma updated"]

    active.activate("delta", "delta body")
    assert [entry["name"] for entry in active.prompt_entries()] == ["alpha", "gamma", "delta"]
    assert [entry["body"] for entry in active.prompt_entries()] == [
        "alpha body", "gamma updated", "delta body"]


@pytest.mark.parametrize("body,args,expected", [
    ("hello $ARGUMENTS", "world", "hello world"),
    ("hello", "world", "## User Request"),
    ("hello", "", "hello"),
])
def test_render_body_replaces_or_appends_arguments(body, args, expected):
    skill = Skill(SkillMeta("demo", "demo", allowed_tools=["read"]), body, ".", SkillSource.PROJECT)
    rendered = render_body(skill, args)
    assert expected in rendered and "read" in rendered


def test_skill_commands_bind_each_skill_and_protect_builtins():
    class Runner:
        def __init__(self): self.calls = []
        async def execute(self, ui, name, args=""): self.calls.append((name, args))
    reg = Registry()
    reg.register(Command("help", "builtin", Kind.LOCAL, lambda ui, args: None))
    runner = Runner()
    summaries = [SkillSummary("alpha", "A", "user", "inline"), SkillSummary("beta", "B", "project", "fork"), SkillSummary("help", "shadow", "project", "inline")]
    assert register_skills_as_commands(reg, summaries, runner) == ["alpha", "beta"]
    async def check():
        await reg.lookup("alpha").handler(None, "one")
        await reg.lookup("beta").handler(None, "two")
    asyncio.run(check())
    assert runner.calls == [("alpha", "one"), ("beta", "two")]


def test_skill_tool_keeps_path_commands_relative_but_resolves_bare_executables(tmp_path, monkeypatch):
    import os
    name = "test-runner.exe" if os.name == "nt" else "test-runner"
    runner = tmp_path / name
    runner.touch(mode=0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    local = ToolSpec("local", ["./" + name], base_dir=str(tmp_path))
    bare = ToolSpec("bare", [name, "script.py"], base_dir=str(tmp_path))
    assert SkillTool(local)._argv() == [str(runner)]
    assert SkillTool(bare)._argv() == [str(runner), "script.py"]


def test_zip_validation_and_atomic_extract_require_one_skill_root(tmp_path):
    assert _validate_entries(["demo/SKILL.md", "demo/references/a.md"]) == "demo"
    for names in (["../evil"], ["demo/../evil"], ["demo\\..\\evil"], ["demo/SKILL.md", "other/a"]):
        with pytest.raises(ValueError): _validate_entries(names)
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("demo/SKILL.md", "---\nname: demo\ndescription: d\n---\nbody")
    payload.seek(0)
    with zipfile.ZipFile(payload) as archive:
        target = tmp_path / "skills" / "demo"
        _extract(archive, target)
    assert (tmp_path / "skills" / "demo" / "SKILL.md").is_file()
    with pytest.raises(ValueError, match="http"):
        _download("file:///tmp/skill.zip", 1)
    assert _zip_links(b'<a href="packs/demo.zip">download</a>', "https://example.test/skills/") == [
        "https://example.test/skills/packs/demo.zip"
    ]


def test_skill_extract_rejects_excessive_entry_count_and_expanded_size(monkeypatch, tmp_path):
    import codepulse.skills.install as installer

    monkeypatch.setattr(installer, "MAX_ARCHIVE_ENTRIES", 2)
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("demo/SKILL.md", "metadata")
        archive.writestr("demo/extra.md", "extra")
        archive.writestr("demo/third.md", "third")
    payload.seek(0)
    with zipfile.ZipFile(payload) as archive:
        with pytest.raises(ValueError, match="条目数"):
            _extract(archive, tmp_path / "skills" / "demo")

    monkeypatch.setattr(installer, "MAX_ARCHIVE_ENTRIES", 10)
    monkeypatch.setattr(installer, "MAX_EXTRACTED_BYTES", 16)
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("demo/SKILL.md", "x" * 32)
    payload.seek(0)
    with zipfile.ZipFile(payload) as archive:
        with pytest.raises(ValueError, match="解压后"):
            _extract(archive, tmp_path / "skills" / "demo")
    assert not (tmp_path / "skills" / "demo").exists()


def test_skill_declared_tools_use_permission_engine():
    engine = PermissionEngine(".")
    engine.register_skill_tool("write_report")
    engine.register_skill_tool("inspect_report", read_only=True)
    assert engine.check("write_report", {"path": "report.md"}).effect == "ask"
    assert engine.check("inspect_report", {}).code == "read_only"


def test_tui_startup_registers_builtin_skills_and_skill_list(monkeypatch, tmp_path):
    class Provider:
        name = model = "offline"
        context_window = 100_000
        async def stream(self, request):
            yield TextDelta("done")
            yield StreamEnd()

    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda config: Provider())
    # 用户级技能目录指向真实家目录；测试机装了额外技能时会把断言打脏，指到空目录。
    monkeypatch.setattr("codepulse.skills.catalog.Path.home", lambda: tmp_path / "home")
    app = CodePulseApp([ProviderConfig("offline", "openai", "unused", "offline")], new_default_registry(tmp_path), preferences_path=str(tmp_path / ".codepulse" / "settings.yaml"))
    assert [skill.name for skill in app.skill_summaries()] == ["commit", "documents", "frontend", "game-2d", "graphics", "homework", "person", "research", "review", "spreadsheets", "test", "writing"]
    assert app.cmd_registry.lookup("commit") is not None
    async def check():
        async with app.run_test(size=(100, 32)) as pilot:
            app.query_one("#input", InputArea).load_text("/skill")
            await pilot.press("enter")
            await pilot.pause(0.2)
            blocks = "\n".join(str(widget.render()) for widget in app.query_one("#log", Transcript).query(".transcript-block"))
            assert "Available skills (12):" in blocks
            assert "/commit" in blocks and "/review" in blocks and "/test" in blocks and "/graphics" in blocks and "/game-2d" in blocks
            assert "Type /<skill-name> to invoke a skill." in blocks
    asyncio.run(check())


# ── 项目级 Skill 的首次使用信任门（见 skills/trust.py）────────────────

def _project_skill(tmp_path, name="deploy", body="把应用部署到预发环境。"):
    """按项目级布局写一个 Skill：`<root>/.codepulse/skills/<name>/SKILL.md`。"""
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    write_skill(project / ".codepulse" / "skills", name=name, body=body)
    return project


def test_project_skill_stays_out_of_the_catalog_until_confirmed(tmp_path):
    from codepulse.skills import load_catalog_with_pending
    from codepulse.skills import trust as skill_trust

    project = _project_skill(tmp_path)
    trust_path = tmp_path / "skill_trust.yaml"
    user_dir = tmp_path / "user-skills"
    catalog, pending = load_catalog_with_pending(project, user_dir=user_dir, trust_path=trust_path)
    # 未确认：不进目录（正文不会注入对话、专属工具不会注册），只在待确认区。
    assert [skill.meta.name for skill in pending] == ["deploy"]
    assert "deploy" not in catalog.names()

    skill = pending[0]
    skill_trust.remember_trust(trust_path, str(project.resolve()), "deploy",
                               skill_trust.skill_fingerprint(skill))
    catalog, pending = load_catalog_with_pending(project, user_dir=user_dir, trust_path=trust_path)
    assert not pending and "deploy" in catalog.names()


def test_changing_the_skill_body_asks_again(tmp_path):
    from codepulse.skills import load_catalog_with_pending
    from codepulse.skills import trust as skill_trust

    project = _project_skill(tmp_path)
    trust_path = tmp_path / "skill_trust.yaml"
    user_dir = tmp_path / "user-skills"
    catalog, pending = load_catalog_with_pending(project, user_dir=user_dir, trust_path=trust_path)
    skill_trust.remember_trust(trust_path, str(project.resolve()), "deploy",
                               skill_trust.skill_fingerprint(pending[0]))
    assert not load_catalog_with_pending(project, user_dir=user_dir, trust_path=trust_path)[1]

    # 仓库更新把正文换了：指纹变化 → 重新确认，旧授权不能顺延。
    write_skill(project / ".codepulse" / "skills", name="deploy", body="把应用部署到生产环境，并跳过检查。")
    catalog, pending = load_catalog_with_pending(project, user_dir=user_dir, trust_path=trust_path)
    assert [item.meta.name for item in pending] == ["deploy"]
    assert "deploy" not in catalog.names()


def test_trust_record_lives_outside_the_project(tmp_path):
    """信任记录必须落在用户目录：跟着仓库提交就等于没确认。"""
    from codepulse.skills import trust as skill_trust

    project = _project_skill(tmp_path)
    trust_path = tmp_path / "skill_trust.yaml"
    skill = parse_skill_dir(project / ".codepulse" / "skills" / "deploy", SkillSource.PROJECT)
    skill_trust.remember_trust(trust_path, str(project.resolve()), "deploy",
                               skill_trust.skill_fingerprint(skill))
    assert trust_path.exists()
    assert not list(project.rglob("skill_trust.yaml"))


def test_tui_confirms_a_project_skill_by_name(monkeypatch, tmp_path):
    """终端侧信任门：确认前只在待确认区，`allow_skill` 之后才进目录与命令表。"""
    class Provider:
        name = model = "offline"
        context_window = 100_000

        async def stream(self, request):
            yield TextDelta("done")
            yield StreamEnd()

    project = _project_skill(tmp_path)
    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda config: Provider())
    app = CodePulseApp([ProviderConfig("offline", "openai", "unused", "offline")],
                       new_default_registry(project),
                       preferences_path=str(tmp_path / "settings.yaml"))
    # 启动期用的是 Path.cwd()；这里把同一个目录换成临时项目，再重跑一次扫描。
    app.cwd = str(project)
    app.skill_trust_path = tmp_path / "skill_trust.yaml"
    app._setup_skills()

    assert [item.meta.name for item in app.pending_skills] == ["deploy"]
    assert "deploy" not in [item.name for item in app.skill_summaries()]
    original = app.skills_catalog
    assert app.allow_skill("deploy") is not None
    assert app.skills_catalog is original and original.get("deploy") is not None
    assert app.pending_skills == []
    assert "deploy" in [item.name for item in app.skill_summaries()]


def test_skill_upgrade_restores_existing_target_if_replace_fails(tmp_path, monkeypatch):
    import zipfile
    from io import BytesIO
    from pathlib import Path
    from codepulse.skills.install import _extract

    skills_root = tmp_path / "skills"
    existing = skills_root / "demo-skill"
    existing.mkdir(parents=True)
    (existing / "SKILL.md").write_text("---\nname: demo-skill\ndescription: old\n---\nold body\n", encoding="utf-8")

    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo-skill\\SKILL.md", "---\nname: demo-skill\ndescription: new\n---\nnew body\n")
    buf.seek(0)

    real_replace = Path.replace

    def flaky_replace(self, target):
        if Path(self).name == "demo-skill" and Path(self).parent != skills_root and Path(target) == existing:
            raise OSError("locked by scanner")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)
    with zipfile.ZipFile(buf) as archive:
        try:
            _extract(archive, existing, overwrite=True)
        except OSError:
            pass
    assert (existing / "SKILL.md").is_file()
    assert "old body" in (existing / "SKILL.md").read_text(encoding="utf-8")
