"""Connection edits preserve generation policy without exposing runtime tuning."""
from dataclasses import replace

from PySide6.QtWidgets import QWidget
from codepulse.reasoning import generation_parameters
from test_desktop_models import qapp, build_page, provider  # noqa: F401


def deepseek(**options):
    return provider('deepseek', 'deepseek-flash', provider='deepseek', **options)


def test_connection_editor_omits_runtime_tuning(qapp, tmp_path):
    page = build_page(tmp_path, [deepseek()])
    page._edit(0)
    editor = page._editor
    for name in ('modelMaxOutput', 'modelTimeout', 'modelThinkingMode', 'modelContextWindow'):
        assert editor.panel.findChild(QWidget, name) is None
    assert not hasattr(editor, '_temperature')


def test_renaming_keeps_existing_model_generation_parameters(qapp, tmp_path):
    original = deepseek(temperature=.6, thinking=True, timeout=90, max_output_tokens=8192)
    page = build_page(tmp_path, [original])
    page._edit(0)
    page._editor._display_name.setText('新的连接名称')
    assert page.flush_pending()
    cfg = page.providers()[0]
    assert (cfg.temperature, cfg.thinking, cfg.timeout, cfg.max_output_tokens) == (.6, True, 90, 8192)
    assert generation_parameters(cfg).get('temperature') is None
    page._edit(0)
    assert page._editor.collect_all()[0] == cfg


def test_group_edit_preserves_each_models_generation_policy(qapp, tmp_path):
    first = deepseek(connection_id='deepseek', thinking=None, temperature=.7, timeout=60)
    second = replace(first, name='deepseek-2', model='deepseek-pro', thinking=False,
                     temperature=.3, timeout=120, max_output_tokens=8192)
    page = build_page(tmp_path, [first, second])
    page._edit(0)
    page._editor._display_name.setText('renamed')
    assert page.flush_pending()
    assert [(cfg.thinking, cfg.temperature, cfg.timeout, cfg.max_output_tokens) for cfg in page.providers()] == [
        (None, .7, 60, 4096), (False, .3, 120, 8192)]


def test_connection_edit_keeps_explicit_generation_overrides(qapp, tmp_path):
    cfg = provider('custom', 'gpt-5.1', temperature=.7, params={'reasoning_effort': 'high'})
    page = build_page(tmp_path, [cfg])
    page._edit(0)
    page._editor._base_url.setText('https://new.example/v1')
    assert page.flush_pending()
    updated = page.providers()[0]
    assert updated.base_url == 'https://new.example/v1'
    assert updated.context_window is None
    assert updated.temperature == .7 and updated.params == cfg.params
