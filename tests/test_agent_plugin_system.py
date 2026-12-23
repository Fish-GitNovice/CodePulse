"""End-to-end tests for CodePulse's unified Agent plugin system (manifest, store, installer, marketplace, desktop UI)."""
from __future__ import annotations

from io import BytesIO
import hashlib
import json
import zipfile

import pytest
from PySide6.QtWidgets import QPushButton

from codepulse.config import load_mcp_servers
from codepulse.desktop.plugins.registry import reload_manifest_plugins, reset_registry
from codepulse.desktop.settings.desktop_plugins import open_plugin_configuration
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.hook.loader import load_with_pending as load_hooks
from codepulse.plugins import (
    PluginInstallError,
    PluginStore,
    inspect_archive_bytes,
    install_from_zip,
    install_marketplace_entry,
    parse_marketplace_json,
)
from codepulse.skills.catalog import scan_skills
from codepulse.skills.types import SkillSource
from codepulse.subagent.catalog import load_catalog as load_subagent_catalog
from codepulse.subagent.definition import Source as SubagentSource
from test_desktop_redesign import app, settle, window  # noqa: F401


def _make_zip(files: dict[str, str], *, symlinks: tuple[str, ...] = ()) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content.encode("utf-8"))
        for link_name in symlinks:
            info = zipfile.ZipInfo(link_name)
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, "target")
    return buf.getvalue()


def _full_bundle_files(prefix: str = "demo-suite/") -> dict[str, str]:
    manifest = {
        "id": "demo-suite",
        "name": "全能示例套件",
        "version": "1.2.0",
        "description": "包含技能、子 Agent、Hook、MCP 与声明式主题的一体化插件。",
        "author": "Test Author",
        "category": "开发效率",
        "skills": "skills",
        "agents": "agents",
        "hooks": "hooks.yaml",
        "theme": "theme.json",
        "mcp_servers": {
            "demo-http": {"type": "http", "url": "https://example.com/mcp"},
            "demo-stdio": {"type": "stdio", "command": "python", "args": ["-V"]},
        },
    }
    return {
        f"{prefix}plugin.json": json.dumps(manifest, ensure_ascii=False),
        f"{prefix}skills/demo-check/SKILL.md": (
            "---\nname: demo-check\ndescription: 示例检查技能\n---\n执行示例检查。\n"
        ),
        f"{prefix}agents/demo-reviewer.md": (
            "---\nname: demo-reviewer\ndescription: 示例子 Agent\n---\n只读审查代码。\n"
        ),
        f"{prefix}hooks.yaml": (
            "hooks:\n"
            "  - name: demo-hook-rule\n"
            "    event: PreToolUse\n"
            "    if: 'tool == \"write\"'\n"
            "    action:\n"
            "      type: shell\n"
            "      command: echo ok\n"
        ),
        f"{prefix}theme.json": json.dumps(
            {
                "light": {"accent": "#7c3aed", "sheet": "#f5f0ff"},
                "dark": {"accent": "#a78bfa", "sheet": "#1b1429"},
            }
        ),
    }


def test_installer_rejects_zip_slip_symlinks_and_bad_manifests():
    bad_slip = _make_zip({"../escape.txt": "boom"})
    with pytest.raises(PluginInstallError, match="不安全路径"):
        inspect_archive_bytes(bad_slip)

    bad_symlink = _make_zip(
        {"demo/plugin.json": json.dumps({"id": "demo", "name": "Demo"})},
        symlinks=("demo/link",),
    )
    with pytest.raises(PluginInstallError, match="符号链接"):
        inspect_archive_bytes(bad_symlink)

    bad_id = _make_zip({"plugin.json": json.dumps({"id": "Bad_ID!", "name": "Bad"})})
    with pytest.raises(PluginInstallError, match="id 不合法"):
        inspect_archive_bytes(bad_id)


def test_inspection_detects_components_and_executable_risks():
    data = _make_zip(_full_bundle_files())
    inspection = inspect_archive_bytes(data)
    assert inspection.manifest.id == "demo-suite"
    assert inspection.skill_names == ("demo-check",)
    assert inspection.agent_names == ("demo-reviewer",)
    assert inspection.hook_count == 1
    assert inspection.mcp_names == ("demo-http", "demo-stdio")
    assert inspection.has_theme is True
    assert inspection.has_risks is True
    assert any("MCP 服务 demo-stdio" in w for w in inspection.risk_warnings)
    assert any("Hook 规则" in w for w in inspection.risk_warnings)


@pytest.mark.parametrize("change", ["disable", "revoke", "rewrite", "reapprove"])
def test_loaded_extensions_stop_on_approval_change(tmp_path, monkeypatch, change):
    import asyncio
    import os
    from types import SimpleNamespace
    from codepulse.mcp.client import MCPClient, MCPError, _StdioTransport
    from codepulse.skills import trust
    from codepulse.tool.skill_tool import SkillTool

    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    files = _full_bundle_files()
    files["demo-suite/skills/demo-check/tool.json"] = json.dumps({
        "tools": [{"name": "demo-check-tool", "command": ["python", "check.py"]}],
    })
    files["demo-suite/skills/demo-check/check.py"] = "print(1)"
    package = tmp_path / "bundle.zip"
    package.write_bytes(_make_zip(files))
    store = PluginStore()
    installed = install_from_zip(package, store, enable=True)
    skill = next(s for s in scan_skills(tmp_path) if s.meta.name == "demo-check")
    tool = SkillTool(skill.tool_specs[0])
    catalog = load_subagent_catalog(tmp_path)
    hooks, _ = load_hooks(tmp_path)
    cfg = next(s for s in load_mcp_servers(tmp_path) if s.name == "demo-stdio")
    client = MCPClient(cfg)
    assert _StdioTransport(cfg, tmp_path).cwd == installed.root.resolve()
    calls = []

    async def run(**kwargs):
        calls.append(kwargs["cwd"])
        return SimpleNamespace(timed_out=False, exit_code=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("codepulse.hook.executor.run_process", run)
    monkeypatch.setattr("codepulse.tool.skill_tool.run_process", lambda **_: pytest.fail("stale script"))
    trust.verify_project_body(skill, skill.prompt_body, trust_path=None, work_dir=None)
    assert catalog.resolve("Demo-Reviewer") is not None
    asyncio.run(hooks.dispatch("PreToolUse", {"tool_name": "write"}))
    assert calls == [str(installed.root)]
    if change == "disable":
        assert store.set_enabled(installed.id, False)
    elif change == "revoke":
        store.trust_file.unlink()
    else:
        script = installed.root / "skills/demo-check/check.py"
        stamp = script.stat()
        script.write_bytes(b"print(2)")
        os.utime(script, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        if change == "reapprove":
            assert store.set_enabled(installed.id, True)
            assert load_subagent_catalog(tmp_path).resolve("demo-reviewer") is not None
    with pytest.raises(ValueError, match="插件"):
        trust.verify_project_body(skill, skill.prompt_body, trust_path=None, work_dir=None)
    assert asyncio.run(tool.execute({})).code == "plugin_untrusted"
    assert catalog.resolve("Demo-Reviewer") is None
    asyncio.run(hooks.dispatch("PreToolUse", {"tool_name": "write"}))
    assert len(calls) == 1
    with pytest.raises(MCPError, match="插件"):
        asyncio.run(client.connect())
    client.transport = object()
    result = asyncio.run(client.call_tool("test", {}, allow_reconnect=False))
    assert result.is_error and "插件" in result.content


def test_unified_plugin_wires_skills_agents_hooks_and_mcp_with_toggle_and_uninstall(monkeypatch, tmp_path):
    codepulse_home = tmp_path / "cp_home"
    project = tmp_path / "project"
    project.mkdir(parents=True)
    monkeypatch.setenv("CODEPULSE_HOME", str(codepulse_home))

    zip_path = tmp_path / "demo-suite.zip"
    zip_path.write_bytes(_make_zip(_full_bundle_files(prefix="github-wrapper-main/")))

    store = PluginStore()
    installed = install_from_zip(zip_path, store, enable=True)
    assert installed.id == "demo-suite"
    assert store.is_enabled("demo-suite") is True

    # 1. Skills wired
    skills = {s.meta.name: s for s in scan_skills(project)}
    assert "demo-check" in skills
    assert skills["demo-check"].source is SkillSource.PLUGIN

    # 2. Subagents wired
    subagents = load_subagent_catalog(project)
    demo_agent = subagents.resolve("demo-reviewer")
    assert demo_agent is not None
    assert demo_agent.source is SubagentSource.PLUGIN

    # 3. Hooks wired
    hook_engine, _pending = load_hooks(project)
    assert any(rule.name == "demo-hook-rule" for rule in hook_engine.rules)

    # 4. MCP wired (and user/project can override)
    mcps = {srv.name: srv for srv in load_mcp_servers(project)}
    assert "demo-http" in mcps and mcps["demo-http"].url == "https://example.com/mcp"
    assert "demo-stdio" in mcps

    # Disabling the plugin cleanly deactivates ALL 4 components at once.
    assert store.set_enabled("demo-suite", False) is True
    assert "demo-check" not in {s.meta.name for s in scan_skills(project)}
    assert load_subagent_catalog(project).resolve("demo-reviewer") is None
    assert not any(rule.name == "demo-hook-rule" for rule in load_hooks(project)[0].rules)
    assert "demo-http" not in {srv.name for srv in load_mcp_servers(project)}

    # Re-enabling restores them, and uninstalling removes everything from disk.
    assert store.set_enabled("demo-suite", True) is True
    assert "demo-check" in {s.meta.name for s in scan_skills(project)}
    assert store.uninstall("demo-suite") is True
    assert store.get("demo-suite") is None
    assert not (store.installed_dir / "demo-suite").exists()
    assert "demo-check" not in {s.meta.name for s in scan_skills(project)}


def test_marketplace_parsing_and_starter_bundle_install(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "cp_home"))
    bundle_bytes = _make_zip(_full_bundle_files())
    raw = json.dumps(
        {
            "name": "社区测试源",
            "plugins": [
                {
                    "id": "demo-suite",
                    "sha256": hashlib.sha256(bundle_bytes).hexdigest(),
                    "name": "远程助手",
                    "version": "1.2.0",
                    "description": "来自远程市场源的插件",
                    "capabilities": ["Skill", "MCP"],
                    "download_url": "https://example.com/remote-helper.zip",
                }
            ],
        }
    ).encode("utf-8")
    entries = parse_marketplace_json(raw)
    assert len(entries) == 1
    assert entries[0].id == "demo-suite"
    assert entries[0].registry_name == "社区测试源"

    from codepulse.plugins import marketplace as inst_mod
    monkeypatch.setattr(inst_mod, "download_bytes", lambda _url, **_kw: bundle_bytes)
    store = PluginStore()
    installed = install_marketplace_entry(entries[0], store, enable=True)
    assert installed.inspection.skill_names == ("demo-check",)
    assert installed.inspection.agent_names == ("demo-reviewer",)


def test_desktop_plugins_page_marketplace_install_declarative_theme_and_uninstall(window, monkeypatch, tmp_path):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "cp_home"))
    from codepulse.desktop.settings import desktop_plugins as dp_mod
    monkeypatch.setattr(dp_mod.QMessageBox, "question", lambda *args: dp_mod.QMessageBox.StandardButton.Yes)
    from codepulse.plugins import marketplace as mp_mod

    remote_skill_zip = _make_zip(
        {
            "remote-kit/plugin.json": json.dumps(
                {
                    "id": "remote-kit",
                    "name": "远程审查测试包",
                    "version": "1.0.0",
                    "description": "测试远程市场安装的技能与子 Agent",
                    "skills": "skills",
                    "agents": "agents",
                },
                ensure_ascii=False,
            ),
            "remote-kit/skills/test-review/SKILL.md": (
                "---\nname: test-review\ndescription: test review skill\n---\nReview steps.\n"
            ),
            "remote-kit/agents/test-auditor.md": (
                "---\nname: test-auditor\ndescription: test auditor agent\n---\nAudit code.\n"
            ),
        }
    )
    remote_theme_zip = _make_zip(
        {
            "remote-theme/plugin.json": json.dumps(
                {
                    "id": "remote-theme",
                    "name": "远程声明式主题",
                    "version": "1.0.0",
                    "description": "测试零代码声明式主题包",
                    "theme": "theme.json",
                },
                ensure_ascii=False,
            ),
            "remote-theme/theme.json": json.dumps(
                {
                    "light": {"accent": "#0d9488"},
                    "dark": {"accent": "#2dd4bf"},
                }
            ),
        }
    )
    market_json = json.dumps(
        {
            "name": "测试订阅市场",
            "plugins": [
                {
                    "id": "remote-kit",
                    "name": "远程审查测试包",
                    "version": "1.0.0",
                    "description": "测试远程市场安装",
                    "download_url": "https://example.com/remote-kit.zip",
                    "sha256": hashlib.sha256(remote_skill_zip).hexdigest(),
                },
                {
                    "id": "remote-theme",
                    "name": "远程声明式主题",
                    "version": "1.0.0",
                    "description": "测试声明式主题",
                    "download_url": "https://example.com/remote-theme.zip",
                    "sha256": hashlib.sha256(remote_theme_zip).hexdigest(),
                },
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")

    def _fake_download(url: str) -> bytes:
        if url.endswith("marketplace.json"):
            return market_json
        if url.endswith("remote-kit.zip"):
            return remote_skill_zip
        if url.endswith("remote-theme.zip"):
            return remote_theme_zip
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(dp_mod, "download_bytes", _fake_download)
    monkeypatch.setattr(mp_mod, "download_bytes", _fake_download)

    try:
        reset_registry(discovered=False)
        reload_manifest_plugins()
        window._open_plugins()
        settle(window)
        page = window._plugins_page
        catalog = page.catalog

        # Marketplace starts empty with no hardcoded starter bundles
        catalog.market_tab.click()
        settle(window)
        assert catalog.market_cards == {}
        assert catalog.empty.isVisible()

        # Load remote registry and install remote-kit
        assert page.load_marketplace_registry("https://example.com/marketplace.json", async_mode=False) is True
        settle(window)
        assert "remote-kit" in catalog.market_cards
        remote_kit_entry = next(e for e in catalog.market_entries if e.id == "remote-kit")
        key_file = tmp_path / "cp_home" / "marketplace-index-keys.json"

        def change_key_during_confirmation(*args):
            key_file.parent.mkdir(exist_ok=True, parents=True)
            key_file.write_text(json.dumps({remote_kit_entry.registry_url: "new-pin"}))
            return dp_mod.QMessageBox.StandardButton.Yes

        with monkeypatch.context() as patch:
            patch.setattr(dp_mod.QMessageBox, "question", change_key_during_confirmation)
            assert not page.install_market_entry(remote_kit_entry, confirm_remote=True, async_mode=False)
            assert "刷新市场" in page.error.text()
            assert page.store.get("remote-kit") is None
        key_file.unlink()
        assert page.install_market_entry(remote_kit_entry, confirm_remote=True, async_mode=False) is True
        settle(window)

        # Installed immediately & reflected in both Marketplace badge and All Plugins tab
        assert not catalog.market_cards["remote-kit"].install_btn.isEnabled()
        assert catalog.market_cards["remote-kit"].install_btn.text() == "已安装"
        catalog.all_tab.click()
        settle(window)
        assert "remote-kit" in catalog.cards
        assert window.skills_catalog.get("test-review") is not None
        assert window.subagent_catalog.resolve("test-auditor") is not None

        # Open manifest plugin details page
        open_plugin_configuration(window, "remote-kit")
        settle(window)
        assert window._settings_dialog is not None
        assert window._settings_dialog._plugin_id == "remote-kit"
        assert window.destination_title.text() == "插件 / 远程审查测试包"
        window._settings_dialog.reject()
        settle(window)

        # Install zero-code declarative theme pack from Marketplace
        theme_entry = next(e for e in catalog.market_entries if e.id == "remote-theme")
        assert page.install_market_entry(theme_entry, confirm_remote=True, async_mode=False) is True
        settle(window)
        assert theme.animation_enabled() is True
        expected_accent = "#2dd4bf" if theme.is_dark() else "#0d9488"
        assert theme.token("accent") == expected_accent

        # Import a local .zip plugin directly
        zip_path = tmp_path / "local-pack.zip"
        zip_path.write_bytes(_make_zip(_full_bundle_files()))
        assert page.install_zip_path(str(zip_path), confirm=False) is True
        settle(window)
        assert "demo-suite" in page.catalog.cards
        assert not page.store.get("demo-suite").enabled

        # Uninstall all user-installed plugins cleanly
        for pid in ("demo-suite", "remote-theme", "remote-kit"):
            assert page.uninstall_plugin(pid, confirm=False) is True
        settle(window)
        assert "remote-kit" not in page.catalog.cards
        assert window.skills_catalog.get("test-review") is None
        assert window.subagent_catalog.resolve("test-auditor") is None
        assert page.findChild(QPushButton, "pluginImportZip") is not None
    finally:
        reset_registry(discovered=False)
        reload_manifest_plugins()
        theme.set_animation_theme(False)


def test_async_url_install_version_update_and_registry_management(window, monkeypatch, tmp_path):
    from PySide6.QtCore import QElapsedTimer
    from PySide6.QtWidgets import QApplication

    from codepulse.desktop.settings import desktop_plugins as dp_mod
    monkeypatch.setattr(dp_mod.QMessageBox, "question", lambda *args: dp_mod.QMessageBox.StandardButton.Yes)
    from codepulse.plugins import MarketplaceEntry, is_newer_version

    assert is_newer_version("1.10.0", "1.2.0") is True
    assert is_newer_version("2.0.0", "1.9.9") is True
    assert is_newer_version("1.0.0", "1.0.0") is False
    assert is_newer_version("1.0.0", "1.2.0") is False

    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "cp_home"))
    v1_zip = _make_zip(_full_bundle_files(prefix="demo-suite/"))
    v2_files = _full_bundle_files(prefix="demo-suite/")
    v2_manifest = json.loads(v2_files["demo-suite/plugin.json"])
    v2_manifest["version"] = "2.1.0"
    v2_files["demo-suite/plugin.json"] = json.dumps(v2_manifest, ensure_ascii=False)
    v2_zip = _make_zip(v2_files)

    registry_payload = json.dumps(
        {
            "name": "测试异步市场",
            "plugins": [
                {
                    "id": "demo-suite",
                    "name": "全能示例套件",
                    "version": "2.1.0",
                    "description": "升级版插件",
                    "capabilities": ["1 技能", "2 MCP"],
                    "download_url": "https://example.com/demo-suite-v2.zip",
                    "sha256": hashlib.sha256(v2_zip).hexdigest(),
                }
            ],
        }
    ).encode("utf-8")

    def fake_download(url: str, **_kw):
        if url.endswith("v1.zip"):
            return v1_zip
        if url.endswith("v2.zip"):
            return v2_zip
        if url.endswith("marketplace.json"):
            return registry_payload
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(dp_mod, "download_bytes", fake_download)
    monkeypatch.setattr("codepulse.plugins.marketplace.download_bytes", fake_download)

    def _wait_tasks(page, timeout_ms: int = 5000):
        timer = QElapsedTimer()
        timer.start()
        qapp = QApplication.instance()
        while page._tasks and timer.elapsed() < timeout_ms:
            qapp.processEvents()
        settle(window)
        assert not page._tasks

    try:
        reset_registry(discovered=False)
        reload_manifest_plugins()
        window._open_plugins()
        settle(window)
        page = window._plugins_page

        # 1. Async URL install of v1.2.0 off GUI thread
        assert page.install_url_direct("https://example.com/demo-suite-v1.zip", confirm=True, async_mode=True) is True
        _wait_tasks(page)
        assert not page.catalog.busy_banner.isVisible()
        assert page.store.get("demo-suite").manifest.version == "1.2.0"

        # Disable plugin before updating to verify update preserves enabled=False
        assert page.store.set_enabled("demo-suite", False) is True
        reload_manifest_plugins()
        page.refresh()

        # 2. Async load remote marketplace.json showing v2.1.0 update
        assert page.load_marketplace_registry("https://example.com/marketplace.json", async_mode=True) is True
        _wait_tasks(page)
        assert "https://example.com/marketplace.json" in page.store.list_registries()
        card = page.catalog.market_cards["demo-suite"]
        assert card.install_btn.isEnabled()
        assert card.install_btn.text() == "更新至 v2.1.0"
        assert card.install_btn.objectName() == "marketUpdate_demo-suite"

        # 3. One-click async update preserves disabled state and bumps version to 2.1.0
        entry = MarketplaceEntry(
            id="demo-suite",
            name="全能示例套件",
            version="2.1.0",
            description="升级版插件",
            download_url="https://example.com/demo-suite-v2.zip",
            sha256=hashlib.sha256(v2_zip).hexdigest(),
        )
        assert page.install_market_entry(entry, confirm_remote=True, async_mode=True) is True
        _wait_tasks(page)
        updated = page.store.get("demo-suite")
        assert updated is not None and updated.manifest.version == "2.1.0"
        assert updated.enabled is False
        assert not page.catalog.market_cards["demo-suite"].install_btn.isEnabled()
        assert page.catalog.market_cards["demo-suite"].install_btn.text() == "已安装"

        # 4. Uninstall clears stale mcp_summary entries
        window.mcp_summary = [("demo-http", "已连接"), ("unrelated-srv", "已连接")]
        assert page.uninstall_plugin("demo-suite", confirm=False) is True
        settle(window)
        assert ("demo-http", "已连接") not in window.mcp_summary
        assert ("unrelated-srv", "已连接") in window.mcp_summary

        # 5. Remove registry cleanly
        assert page.remove_marketplace_registry("https://example.com/marketplace.json") is True
        _wait_tasks(page)
        assert "https://example.com/marketplace.json" not in page.store.list_registries()
    finally:
        reset_registry(discovered=False)
        reload_manifest_plugins()
        theme.set_animation_theme(False)


def test_connection_pool_evict_closes_idle_and_retires_active():
    import asyncio

    from codepulse.session.resources import ConnectionPool

    class _FakeMCP:
        def __init__(self):
            self.closed = 0

        async def close(self):
            self.closed += 1

    async def _scenario():
        pool = ConnectionPool()
        idle_mcp = _FakeMCP()
        lease1 = await pool.acquire("mcp", "k1", lambda: asyncio.sleep(0, result=idle_mcp))
        await pool.release([lease1])
        assert idle_mcp.closed == 0

        # Idle pooled MCP closes immediately on evict("mcp")
        evicted = await pool.evict("mcp")
        assert evicted == 1
        assert idle_mcp.closed == 1

        # Active in-use MCP is retired (not killed mid-turn) and closed upon release()
        busy_mcp = _FakeMCP()
        lease2 = await pool.acquire("mcp", "k2", lambda: asyncio.sleep(0, result=busy_mcp))
        evicted_busy = await pool.evict("mcp")
        assert evicted_busy == 0
        assert busy_mcp.closed == 0
        await pool.release([lease2])
        assert busy_mcp.closed == 1

    asyncio.run(_scenario())
