"""Offline click-path benchmark with isolated settings, projects and caches.

Run with QT_QPA_PLATFORM=offscreen; --output saves machine-readable timings.
Fixtures are synthetic. No user configuration, network, or terminal is opened.
"""
from __future__ import annotations

import argparse
import cProfile
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import pstats
import subprocess
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from PySide6.QtCore import QEvent, QSettings, Qt
from PySide6.QtWidgets import QApplication
import yaml

from codepulse.desktop import desktop_glass
from codepulse.desktop.workspace import desktop_workspace_terminal
from codepulse.config import Config, ProviderConfig, provider_mapping
from codepulse.conversation import Conversation
from codepulse.sessions import save_session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--profile', action='store_true', help='Adds profiling overhead; use only to locate bottlenecks')
    parser.add_argument('--screenshot', type=Path, help='Save the synthetic large model menu for visual review')
    args = parser.parse_args()
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    app.setQuitOnLastWindowClosed(False)
    measurements = []

    def measure(name, action, ready=None):
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        started = time.perf_counter()
        action()
        returned = time.perf_counter()
        deadline = started + 20
        while True:
            app.processEvents()
            if ready is None or ready() or time.perf_counter() > deadline:
                break
            time.sleep(.002)
        row = dict(action=name, handler_ms=round((returned-started)*1000, 1),
                   settled_ms=round((time.perf_counter()-started)*1000, 1))
        if ready is not None:
            row['ready'] = bool(ready())
        measurements.append(row)
        print(json.dumps(row), flush=True)

    with tempfile.TemporaryDirectory(prefix='codepulse-click-bench-') as temporary, ExitStack() as mocks:
        root = Path(temporary)
        project = root/'project'
        project.mkdir()
        mocks.enter_context(patch.dict(os.environ, CODEPULSE_CACHE_DIR=str(root/'cache')))
        providers = [ProviderConfig(f'offline-{i}', 'openai-compat', 'offline-key',
                                    f'test-model-{i}', connection_id=f'connection-{i//10}') for i in range(100)]
        config = project/'.codepulse/config.yaml'
        config.parent.mkdir()
        workflow = {str(i): dict(class_type='Example', inputs=dict(text='synthetic text '*12, value=i))
                    for i in range(300)}
        config.write_text(yaml.safe_dump(dict(providers=[provider_mapping(p) for p in providers],
            image_generation=dict(backend='comfyui', comfyui=dict(workflow=workflow)),
            video_generation=dict(workflow=workflow))), encoding='utf-8')
        mocks.enter_context(patch.object(desktop_glass, 'load', lambda _, **_kwargs: Config(providers=providers)))
        mocks.enter_context(patch.object(desktop_glass.SilverDesktopApp, '_make_settings', staticmethod(
            lambda: QSettings(str(root/'settings.ini'), QSettings.Format.IniFormat))))
        mocks.enter_context(patch.object(desktop_glass.SilverDesktopApp, '_general_chat_project',
                                         staticmethod(lambda: root/'general')))
        mocks.enter_context(patch.object(desktop_glass.SilverDesktopApp, '_background_storage_dir',
                                         staticmethod(lambda: root/'backgrounds')))
        mocks.enter_context(patch.object(desktop_workspace_terminal.WorkspaceTerminal, 'start', lambda _: None))
        window = desktop_glass.SilverDesktopApp(project)
        window.user_config_path = root/'absent.yaml'
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window.resize(1600, 1000)
        window.show()
        for _ in range(4):
            app.processEvents()
        workspace = window.file_workspace
        profiler = cProfile.Profile()
        if args.profile:
            profiler.enable()
        try:
            measure('new_chat', lambda: window.new_chat(silent=True))
            for i in range(2):
                measure(f'sidebar_toggle_{i}', window._toggle_sidebar)
                measure(f'workspace_toggle_{i}', lambda: workspace.set_open(not workspace.requested_open))
            measure('permissions_popup', window.permission_menu.showPopup)
            window.permission_menu.popup.close()
            measure('context_popup', window.context_ring.show_popup)
            window.context_ring.popup.close()
            measure('model_popup', window.provider_menu.showPopup)
            popup = window.provider_menu.popup
            measure('model_choices_100', lambda: popup.open_choices(popup.rows[0]))
            popup.close()
            measure('model_switch', lambda: window.provider_menu.setCurrentIndex(50))
            measure('settings_open', window._open_settings_now)
            measure('settings_models', lambda: window._settings_builder.show_named_category('models'))
            models = window._settings_builder._models_page
            measure('edit_provider_with_workflows', lambda: models._edit(0))
            models._close_editor()
            measure('settings_tools', lambda: window._settings_builder.show_named_category('tools'))
            window._settings_dialog.reject()
            workspace.set_open(True)
            for suffix, source in (('py', 'value = "example" # comment\n'*14000),
                                   ('md', '# Heading\n\nA paragraph with **bold** and `code`.\n\n'*7000)):
                path = project/('large.'+suffix)
                path.write_text(source, encoding='utf-8')
                measure('preview_'+suffix, lambda: workspace.open_file(path),
                        lambda: not workspace._pending('preview'))
            for mode in ('dark', 'light'):
                measure('theme_'+mode+'_with_preview', lambda: window._apply_settings(
                    replace(window.preferences, theme=mode), changed_fields={'theme'}))
            measure('workspace_home', workspace.new_tab)
            measure('workspace_tree', workspace.reveal_workspace)
            measure('workspace_changes', workspace.show_changes, lambda: not workspace._pending('changes'))
            changed_file = project/'changed.py'
            changed_file.write_text(''.join(f'value_{i} = {i}\n' for i in range(6000)), encoding='utf-8')
            measure('turn_changes_6000_lines', lambda: window._show_turn_diff(
                [('changed.py', 6000, 0)], backups={}))
            other = root/'other-project'
            other.mkdir()
            measure('project_switch_first', lambda: window._set_project(other, opened=True, silent=True))
            measure('project_switch_back', lambda: window._set_project(project, opened=True, silent=True))
            git_project = root/'git-project'
            git_project.mkdir()
            initialized = subprocess.run(['git', 'init', '-q', str(git_project)],
                capture_output=True, timeout=10,
                **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}))
            if initialized.returncode == 0:
                measure('project_switch_git_root', lambda: window._set_project(
                    git_project, opened=True, silent=True))
                window._set_project(project, opened=True, silent=True)
            history = Conversation()
            for i in range(150):
                history.add_user(f'问题 {i}: '+'字'*100)
                history.add_assistant(f'回答 {i}: '+'文'*500)
            save_session(str(project), 'benchmark-long', history, title='Benchmark long history')
            measure('long_session_150_turns', lambda: window.conversation_view._request_session_open(
                project, 'benchmark-long', title='Benchmark long history', from_sidebar=True, interactive=True),
                lambda: window.session_id == 'benchmark-long')
            # Stress the picker independently of configured connection forms.
            for i in range(100, 1000):
                window.provider_menu.addItem(f'test-model-{i}', f'offline-{i}')
            window.provider_menu.showPopup()
            popup = window.provider_menu.popup
            measure('model_choices_1000', lambda: popup.open_choices(popup.rows[0]))
            if args.screenshot:
                args.screenshot.parent.mkdir(parents=True, exist_ok=True)
                popup.grab().save(str(args.screenshot))
            popup.close()
        finally:
            if args.profile:
                profiler.disable()
                if args.output:
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    with args.output.with_suffix('.profile.txt').open('w', encoding='utf-8') as stream:
                        pstats.Stats(profiler, stream=stream).sort_stats('cumulative').print_stats(45)
            window.close()
            # Finish cancelled jobs before tearing down QApplication and the
            # temporary project. This wait is outside all click measurements.
            from PySide6.QtCore import QThreadPool
            QThreadPool.globalInstance().waitForDone(20_000)
            app.processEvents()
            window.deleteLater()
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(measurements, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
