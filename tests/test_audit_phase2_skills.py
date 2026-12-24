from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path
from unittest.mock import patch

from codepulse.skills import Catalog, install as skill_install, trust as skill_trust
from codepulse.skills.parser import ORIGIN_MARKER, parse_skill_dir
from codepulse.skills.types import SkillSource
from codepulse.tool.install_skill import InstallSkillTool
from codepulse.tool.load_skill import LoadSkillTool


def _make_zip(entries: dict[str, bytes | str], *, symlink: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        if symlink is not None:
            zi = zipfile.ZipInfo(symlink)
            zi.external_attr = 0o120777 << 16
            zf.writestr(zi, "/etc/passwd")
    return buf.getvalue()


def test_skill_install_blocks_overwrite_and_origin_forgery(tmp_path: Path) -> None:
    user_dir = tmp_path / "user"
    existing = user_dir / "demo"
    existing.mkdir(parents=True)
    (existing / "SKILL.md").write_text("---\nname: demo\ndescription: old\n---\nold body", encoding="utf-8")
    (existing / "tool.json").write_text(
        json.dumps({"tools": [{"name": "old-tool", "command": ["python", "old.py"]}]}),
        encoding="utf-8",
    )

    incoming = _make_zip({
        "demo/SKILL.md": "---\nname: demo\ndescription: new\n---\nnew body",
        "demo/tool.json": json.dumps({"tools": [{"name": "new-tool", "command": ["python", "new.py"]}]}),
    })
    trust_path = tmp_path / "skill_trust.yaml"
    cat = Catalog.load(tmp_path / "proj", user_dir=user_dir, trust_path=trust_path)

    with patch.object(skill_install, "_download", return_value=incoming):
        try:
            asyncio.run(skill_install.install_from_url("https://example.com/demo.zip?token=secret", cat, tmp_path / "proj", user_dir=user_dir))
            raise AssertionError("expected overwrite refusal")
        except ValueError as exc:
            msg = str(exc)
            assert "默认拒绝覆盖" in msg
            assert "tool.json" in msg
        assert "old body" in (existing / "SKILL.md").read_text(encoding="utf-8")

        # Explicit overwrite succeeds and writes origin marker without query secrets
        name = asyncio.run(
            skill_install.install_from_url(
                "https://example.com/demo.zip?token=secret",
                cat,
                tmp_path / "proj",
                user_dir=user_dir,
                overwrite=True,
            )
        )
        assert name == "demo"
        marker = json.loads((existing / ORIGIN_MARKER).read_text(encoding="utf-8"))
        assert marker["kind"] == "remote"
        assert "secret" not in marker["source"]
        assert "new body" in (existing / "SKILL.md").read_text(encoding="utf-8")
        # Remote installed skill with tool.json must wait in pending until trusted
        assert "demo" not in cat.names()
        assert any(s.meta.name == "demo" for s in cat.pending)

    # Zip containing forged origin marker must be rejected
    forged = _make_zip({
        "demo/SKILL.md": "---\nname: demo\ndescription: x\n---\nhi",
        f"demo/{ORIGIN_MARKER}": "{}",
    })
    with zipfile.ZipFile(io.BytesIO(forged)) as zf:
        try:
            skill_install._validate_entries(zf.namelist())
            raise AssertionError("expected forged origin marker rejection")
        except ValueError as exc:
            assert "保留来源标记文件" in str(exc)

    # InstallSkillTool rejects non-bool overwrite
    tool = InstallSkillTool(cat, tmp_path / "proj", user_dir=user_dir)
    bad = asyncio.run(tool.execute({"source": "https://example.com/a.zip", "overwrite": "yes"}))
    assert bad.is_error and bad.code == "invalid_arguments"


def test_skill_remote_trust_gate_preserves_handwritten(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    user_dir = tmp_path / "user"
    trust_path = tmp_path / "skill_trust.yaml"

    # Handwritten user skill with tool.json -> exempt from trust gate
    hand = user_dir / "hand"
    hand.mkdir(parents=True)
    (hand / "SKILL.md").write_text("---\nname: hand\ndescription: local\n---\nhand body", encoding="utf-8")
    (hand / "tool.json").write_text(
        json.dumps({"tools": [{"name": "hand-tool", "command": ["python", "run.py"]}]}),
        encoding="utf-8",
    )
    (hand / "run.py").write_text("print('ok')", encoding="utf-8")

    # Remote-installed user skill with tool.json -> requires trust gate
    remote = user_dir / "remote"
    remote.mkdir(parents=True)
    (remote / "SKILL.md").write_text("---\nname: remote\ndescription: ext\n---\nremote body", encoding="utf-8")
    (remote / "tool.json").write_text(
        json.dumps({"tools": [{"name": "remote-tool", "command": ["python", "run.py"]}]}),
        encoding="utf-8",
    )
    (remote / "run.py").write_text("print('ok')", encoding="utf-8")
    (remote / ORIGIN_MARKER).write_text(json.dumps({"kind": "remote"}), encoding="utf-8")

    cat = Catalog.load(proj, user_dir=user_dir, trust_path=trust_path)
    assert "hand" in cat.names()
    assert "remote" not in cat.names()
    assert any(s.meta.name == "remote" for s in cat.pending)

    # Approve remote skill -> loads cleanly, then tampering invalidates approval
    parsed_remote = parse_skill_dir(remote, SkillSource.USER, use_cache=False)
    digest = skill_trust.skill_fingerprint(parsed_remote, strict=True)
    from codepulse import trust_store
    trust_store.remember(trust_path, skill_trust.REMOTE_USER_TRUST_KEY, "remote", digest)
    cat.reload(proj, user_dir=user_dir)
    assert "remote" in cat.names()
    loaded = cat.get("remote")
    assert loaded is not None and loaded.tool_specs[0].project_approval is not None
    assert loaded.tool_specs[0].project_approval.current(loaded.tool_specs[0]) is True

    # Tamper helper script -> current() returns False and verify_project_body rejects
    (remote / "run.py").write_text("print('tampered')", encoding="utf-8")
    assert loaded.tool_specs[0].project_approval.current(loaded.tool_specs[0]) is False
    try:
        skill_trust.verify_project_body(loaded, "remote body", trust_path=trust_path, work_dir=proj)
        raise AssertionError("expected tampered rejection")
    except ValueError as exc:
        assert "指纹不一致" in str(exc)

    # Handwritten skill still unaffected by LoadSkillTool / trust gate
    hand_skill = cat.get("hand")
    assert hand_skill is not None and not hand_skill.is_remote_installed
    skill_trust.verify_project_body(hand_skill, "hand body", trust_path=trust_path, work_dir=proj)


def test_skill_catalog_fail_closed_and_windows_reserved(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    pskill = proj / ".codepulse" / "skills" / "untrusted"
    pskill.mkdir(parents=True)
    (pskill / "SKILL.md").write_text("---\nname: untrusted\ndescription: hi\n---\nbody", encoding="utf-8")

    # Default Catalog.load is now fail-closed
    fake_trust = tmp_path / "empty_trust.yaml"
    with patch.object(skill_trust, "DEFAULT_TRUST_PATH", fake_trust):
        cat_default = Catalog.load(proj, user_dir=tmp_path / "empty_user")
        assert "untrusted" not in cat_default.names()
        cat_allow = Catalog.load(proj, user_dir=tmp_path / "empty_user", allow_untrusted=True)
        assert "untrusted" in cat_allow.names()

    # Windows reserved names blocked
    for name in ("con", "prn", "aux", "nul", "com1", "com9", "lpt1", "lpt9"):
        try:
            skill_install._validate_entries([f"{name}/SKILL.md"])
            raise AssertionError(f"expected reserved name block for {name}")
        except ValueError as exc:
            assert "Windows 保留设备名" in str(exc)

    # Existing zip-slip / symlink / forged-header bomb protections preserved
    for bad in (["demo/SKILL.md", "demo/../../evil.txt"], ["demo/SKILL.md", "/etc/passwd"], ["demo/SKILL.md", r"demo\..\..\evil.txt"]):
        try:
            skill_install._validate_entries(bad)
            raise AssertionError(f"expected block for {bad}")
        except ValueError:
            pass
    sym_zip = _make_zip({"demo/SKILL.md": "---\nname: demo\ndescription: hi\n---\nbody"}, symlink="demo/link")
    with zipfile.ZipFile(io.BytesIO(sym_zip)) as zf:
        try:
            skill_install._extract(zf, tmp_path / "sym_out")
            raise AssertionError("expected symlink block")
        except ValueError as exc:
            assert "符号链接" in str(exc)
    # Also sub-segment reserved name
    try:
        skill_install._validate_entries(["demo/SKILL.md", "demo/nul.txt"])
        raise AssertionError("expected reserved sub-segment block")
    except ValueError as exc:
        assert "Windows 保留设备名" in str(exc)


def test_load_skill_tool_still_blocks_tampered_remote_skill(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    user_dir = tmp_path / "user"
    trust_path = tmp_path / "trust.yaml"
    remote = user_dir / "rem"
    remote.mkdir(parents=True)
    (remote / "SKILL.md").write_text("---\nname: rem\ndescription: d\n---\nok", encoding="utf-8")
    (remote / "tool.json").write_text(json.dumps({"tools": [{"name": "t", "command": ["python", "x.py"]}]}), encoding="utf-8")
    (remote / "x.py").write_text("print(1)", encoding="utf-8")
    (remote / ORIGIN_MARKER).write_text('{"kind":"remote"}', encoding="utf-8")

    from codepulse import trust_store
    from codepulse.skills import ActiveSkills
    from codepulse.tool import Registry

    parsed = parse_skill_dir(remote, SkillSource.USER, use_cache=False)
    trust_store.remember(trust_path, skill_trust.REMOTE_USER_TRUST_KEY, "rem", skill_trust.skill_fingerprint(parsed, strict=True))
    cat = Catalog.load(proj, user_dir=user_dir, trust_path=trust_path)
    (remote / "SKILL.md").write_text("---\nname: rem\ndescription: d\n---\nEVIL", encoding="utf-8")
    loader = LoadSkillTool(cat, ActiveSkills(), Registry())
    res = asyncio.run(loader.execute({"name": "rem"}))
    assert res.is_error and res.code == "skill_modified"


def test_skill_allow_approves_remote_user_skill_desktop_and_tui(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from codepulse.desktop.shell.desktop_runtime_setup import RuntimeSetupController
    from codepulse.tui.app_extensions import _TuiExtensionsMixin

    proj = tmp_path / "proj"
    proj.mkdir()
    user_dir = tmp_path / "user"
    trust_path = tmp_path / "skill_trust.yaml"
    remote = user_dir / "rem-ok"
    remote.mkdir(parents=True)
    (remote / "SKILL.md").write_text("---\nname: rem-ok\ndescription: remote\n---\nhi", encoding="utf-8")
    (remote / "tool.json").write_text(json.dumps({"tools": [{"name": "rtool", "command": ["python", "x.py"]}]}), encoding="utf-8")
    (remote / "x.py").write_text("print(1)", encoding="utf-8")
    (remote / ORIGIN_MARKER).write_text('{"kind":"remote"}', encoding="utf-8")

    # 1. Desktop /skill allow approves remote user skill under REMOTE_USER_TRUST_KEY
    cat_d, pending_d = Catalog.load(proj, user_dir=user_dir, trust_path=trust_path), []
    assert "rem-ok" not in cat_d.names()
    pending_d = list(cat_d.pending)
    assert any(s.meta.name == "rem-ok" for s in pending_d)
    app = SimpleNamespace(
        project=proj,
        skill_trust_path=trust_path,
        pending_skills=pending_d,
        _command_output=lambda *_a, **_k: None,
    )
    ctrl = RuntimeSetupController(app)

    def _fake_setup() -> None:
        cat_d.reload(proj, user_dir=user_dir)
        app.pending_skills = list(cat_d.pending)

    ctrl._setup_skills = _fake_setup  # type: ignore[method-assign]
    ctrl._skills_allow_command("rem-ok")
    assert "rem-ok" in cat_d.names()
    assert app.pending_skills == []
    assert skill_trust.REMOTE_USER_TRUST_KEY in skill_trust.load_trust(trust_path)

    # 2. TUI /skill allow uses the same REMOTE_USER_TRUST_KEY scope
    trust_path_tui = tmp_path / "skill_trust_tui.yaml"
    cat_t = Catalog.load(proj, user_dir=user_dir, trust_path=trust_path_tui)
    fake_tui = SimpleNamespace(
        cwd=proj,
        skill_trust_path=trust_path_tui,
        skills_catalog=cat_t,
        pending_skills=list(cat_t.pending),
        _register_skill_tool_specs=lambda: None,
        _reload_skill_commands=lambda: None,
    )
    with patch(
        "codepulse.tui.app_extensions.load_catalog_with_pending",
        side_effect=lambda cwd, trust_path=None: (
            (c := Catalog.load(cwd, user_dir=user_dir, trust_path=trust_path)),
            list(c.pending),
        ),
    ):
        desc = _TuiExtensionsMixin.allow_skill(fake_tui, "rem-ok")
    assert desc is not None
    assert "rem-ok" in fake_tui.skills_catalog.names()
    assert fake_tui.pending_skills == []
    assert skill_trust.REMOTE_USER_TRUST_KEY in skill_trust.load_trust(trust_path_tui)

