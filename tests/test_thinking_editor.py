from dataclasses import replace

from codepulse.reasoning import generation_parameters
from test_desktop_models import qapp, build_page, provider  # noqa: F401


def deepseek(**options):
    return provider('deepseek', 'deepseek-flash', provider='deepseek', **options)


def test_default_deepseek_disables_both_temperature_controls_and_explains_why(qapp, tmp_path):
    page = build_page(tmp_path, [deepseek(temperature=.7)])
    page._edit(0)
    editor = page._editor
    assert editor._thinking.currentData() is None
    assert [editor._thinking.itemText(i) for i in range(editor._thinking.count())] == ['使用模型默认', '开启', '关闭']
    assert not editor._temperature_on.isEnabled()
    assert not editor._temperature.isEnabled()
    assert '温度不生效' in editor._sampling_hint.text()
    assert editor._capability_boxes['thinking'].isChecked()


def test_off_restores_temperature_and_switching_modes_keeps_user_value(qapp, tmp_path):
    page = build_page(tmp_path, [deepseek(temperature=.7)])
    page._edit(0)
    editor = page._editor
    editor._thinking.setCurrentIndex(2)
    assert editor._temperature_on.isEnabled() and editor._temperature.isEnabled()
    editor._temperature.setValue(.4)
    editor._thinking.setCurrentIndex(1)
    assert not editor._temperature_on.isEnabled() and editor._temperature.value() == .4
    editor._thinking.setCurrentIndex(2)
    assert editor._temperature.isEnabled() and editor._temperature.value() == .4
    editor._accept()
    cfg = page.providers()[0]
    assert cfg.thinking is False and cfg.temperature == .4
    assert generation_parameters(cfg)['temperature'] == .4
    assert generation_parameters(replace(cfg, thinking=True)).get('temperature') is None


def test_disabled_sampling_value_is_preserved_on_save_and_reopen(qapp, tmp_path):
    page = build_page(tmp_path, [deepseek(temperature=.6, thinking=True)])
    page._edit(0)
    editor = page._editor
    assert editor._temperature_on.isChecked() and not editor._temperature_on.isEnabled()
    editor._accept()
    assert page.providers()[0].temperature == .6
    page._edit(0)
    page._editor._thinking.setCurrentIndex(2)
    assert page._editor._temperature.isEnabled() and page._editor._temperature.value() == .6


def test_unrelated_group_edit_preserves_each_models_thinking_state(qapp, tmp_path):
    first = deepseek(connection_id='deepseek', thinking=None)
    second = replace(first, name='deepseek-2', model='deepseek-pro', thinking=False)
    page = build_page(tmp_path, [first, second])
    page._edit(0)
    page._editor._display_name.setText('renamed')
    page._editor._accept()
    assert [cfg.thinking for cfg in page.providers()] == [None, False]


def test_model_or_protocol_change_refreshes_sampling_policy(qapp, tmp_path):
    page = build_page(tmp_path, [deepseek(temperature=.7)])
    page._edit(0)
    editor = page._editor
    editor._selected_models = ['claude-opus-4-6']
    editor._preset_key = 'anthropic'
    editor._protocol.setCurrentIndex(editor._protocol.findData('anthropic'))
    editor._render_models()
    assert editor._temperature_on.isEnabled()
    editor._thinking.setCurrentIndex(1)
    assert not editor._temperature_on.isEnabled()


def test_custom_protocol_switch_updates_effective_sampling_controls(qapp, tmp_path):
    cfg = provider('custom', 'gpt-5.1', temperature=.7,
                   params={'reasoning_effort': 'high'})
    page = build_page(tmp_path, [cfg])
    page._edit(0)
    editor = page._editor
    assert not editor._temperature_on.isEnabled()
    # The Chat-specific effort is not a Messages thinking toggle.
    editor._protocol.setCurrentIndex(editor._protocol.findData('anthropic'))
    assert editor._temperature_on.isEnabled()
